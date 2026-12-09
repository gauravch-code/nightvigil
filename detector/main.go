// Detector: read-only. Watches opted-in deployments and sends signed alerts to the controller.
// It has no permission to change anything in the cluster.
package main

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

const enabled = "nightvigil.io/enabled"

func sign(secret, ts string, body []byte) string {
	h := hmac.New(sha256.New, []byte(secret))
	h.Write([]byte(ts + "."))
	h.Write(body)
	return hex.EncodeToString(h.Sum(nil))
}

type podMetrics struct {
	Items []struct {
		Metadata   struct{ Name string } `json:"metadata"`
		Timestamp  time.Time             `json:"timestamp"`
		Containers []struct {
			Name  string            `json:"name"`
			Usage map[string]string `json:"usage"`
		} `json:"containers"`
	} `json:"items"`
}

type usage struct {
	bytes int64
	at    time.Time
}

func fetchUsage(ctx context.Context, cs *kubernetes.Clientset, ns string) map[string]usage {
	out := map[string]usage{}
	raw, err := cs.RESTClient().Get().AbsPath("/apis/metrics.k8s.io/v1beta1/namespaces/" + ns + "/pods").DoRaw(ctx)
	if err != nil {
		log.Printf("no metrics for %s (OOM and crash detection still work): %v", ns, err)
		return out
	}
	var pm podMetrics
	if err := json.Unmarshal(raw, &pm); err != nil {
		log.Printf("unreadable metrics for %s: %v", ns, err)
		return out
	}
	for _, it := range pm.Items {
		for _, c := range it.Containers {
			if q, err := resource.ParseQuantity(c.Usage["memory"]); err == nil {
				out[it.Metadata.Name+"/"+c.Name] = usage{q.Value(), it.Timestamp}
			}
		}
	}
	return out
}

func collect(ctx context.Context, cs *kubernetes.Clientset, ns string) ([]Sample, error) {
	deps, err := cs.AppsV1().Deployments(ns).List(ctx, metav1.ListOptions{})
	if err != nil {
		return nil, err
	}
	var out []Sample
	var use map[string]usage
	for _, d := range deps.Items {
		if d.Annotations[enabled] != "true" || d.Spec.Selector == nil || len(d.Spec.Selector.MatchExpressions) > 0 {
			continue
		}
		if use == nil {
			use = fetchUsage(ctx, cs, ns)
		}
		pods, err := cs.CoreV1().Pods(ns).List(ctx, metav1.ListOptions{
			LabelSelector: metav1.FormatLabelSelector(d.Spec.Selector)})
		if err != nil {
			return nil, err
		}
		for _, p := range pods.Items {
			if p.DeletionTimestamp != nil {
				continue
			}
			out = append(out, podSamples(Target{ns, d.Name}, &p, use)...)
		}
		for _, c := range d.Status.Conditions {
			if c.Type == "Progressing" && c.Status == corev1.ConditionFalse && c.Reason == "ProgressDeadlineExceeded" &&
				len(d.Spec.Template.Spec.Containers) > 0 {
				out = append(out, Sample{Target: Target{ns, d.Name}, PodUID: "deployment/" + string(d.UID),
					Container: d.Spec.Template.Spec.Containers[0].Name, RolloutStuck: true})
			}
		}
	}
	return out, nil
}

func podSamples(t Target, p *corev1.Pod, use map[string]usage) []Sample {
	limits := map[string]int64{}
	for _, c := range p.Spec.Containers {
		if q, ok := c.Resources.Limits[corev1.ResourceMemory]; ok {
			limits[c.Name] = q.Value()
		}
	}
	var out []Sample
	for _, c := range p.Status.Conditions {
		if c.Type == corev1.PodScheduled && c.Status == corev1.ConditionFalse && c.Reason == "Unschedulable" &&
			len(p.Spec.Containers) > 0 {
			out = append(out, Sample{Target: t, PodUID: string(p.UID), Container: p.Spec.Containers[0].Name,
				Unschedulable: c.LastTransitionTime.Time})
		}
	}
	for _, st := range p.Status.ContainerStatuses {
		s := Sample{Target: t, PodUID: string(p.UID), Container: st.Name, Restarts: st.RestartCount,
			LimitBytes: limits[st.Name]}
		term := st.LastTerminationState.Terminated
		if st.State.Terminated != nil {
			term = st.State.Terminated
		}
		if term != nil {
			s.LastOOM, s.LastFinished = term.Reason == "OOMKilled", term.FinishedAt.Time
		}
		if r := st.State.Running; r != nil && !st.Ready {
			// counted from whichever is later: the container start or the pod losing readiness, so a
			// container that keeps crashing and coming back never looks like a long unready stretch
			s.Unready = r.StartedAt.Time
			for _, c := range p.Status.Conditions {
				if c.Type == corev1.PodReady && c.Status == corev1.ConditionFalse && c.LastTransitionTime.After(s.Unready) {
					s.Unready = c.LastTransitionTime.Time
				}
			}
		}
		if st.State.Waiting != nil {
			s.Waiting = st.State.Waiting.Reason
			s.BackOff = s.Waiting == "CrashLoopBackOff"
		}
		if u, ok := use[p.Name+"/"+st.Name]; ok {
			s.UsageBytes, s.MetricsWindow = u.bytes, u.at
		}
		out = append(out, s)
	}
	return out
}

type sender struct {
	url, secret string
	http        *http.Client
}

func (s sender) send(ctx context.Context, a Alert) error {
	body, err := json.Marshal(a)
	if err != nil {
		return err
	}
	ts := strconv.FormatInt(time.Now().Unix(), 10)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, s.url+"/v1/alerts", bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Timestamp", ts)
	req.Header.Set("X-Signature", sign(s.secret, ts, body))
	resp, err := s.http.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusAccepted {
		return fmt.Errorf("controller answered %s", resp.Status)
	}
	return nil
}

func env(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

func envInt(k string, def int) int {
	n, err := strconv.Atoi(env(k, strconv.Itoa(def)))
	if err != nil || n <= 0 {
		log.Fatalf("%s must be a positive number", k)
	}
	return n
}

func main() {
	secret, namespaces := os.Getenv("NV_ALERT_SECRET"), strings.Split(os.Getenv("NV_NAMESPACES"), ",")
	if len(secret) < 16 || os.Getenv("NV_NAMESPACES") == "" {
		log.Fatal("NV_ALERT_SECRET (16+ characters) and NV_NAMESPACES are required")
	}
	rc, err := rest.InClusterConfig()
	if err != nil {
		log.Fatal(err)
	}
	rc.Timeout = 10 * time.Second
	cs, err := kubernetes.NewForConfig(rc)
	if err != nil {
		log.Fatal(err)
	}
	every := time.Duration(envInt("NV_INTERVAL_S", 10)) * time.Second
	d := NewDetector(Config{Threshold: float64(envInt("NV_THRESHOLD", 85)), Sustained: envInt("NV_SUSTAINED", 2),
		OOMCount: envInt("NV_OOM_COUNT", 2), OOMWindow: time.Duration(envInt("NV_OOM_WINDOW_S", 600)) * time.Second,
		Pending: time.Duration(envInt("NV_PENDING_S", 90)) * time.Second,
		Unready: time.Duration(envInt("NV_UNREADY_S", 120)) * time.Second})
	out := sender{env("NV_CONTROLLER_URL", "http://nightvigil-controller:8080"), secret,
		&http.Client{Timeout: 5 * time.Second}}
	log.Printf("watching %v every %s", namespaces, every)
	for {
		var all []Sample
		for _, ns := range namespaces {
			ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
			got, err := collect(ctx, cs, strings.TrimSpace(ns))
			cancel()
			if err != nil {
				log.Printf("cannot read %s: %v", ns, err)
				continue
			}
			all = append(all, got...)
		}
		for _, a := range d.Evaluate(time.Now(), all) {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			if err := out.send(ctx, a); err != nil {
				log.Printf("alert %s %s not delivered: %v", a.Kind, a.Target, err)
			} else {
				log.Printf("alert %s %s", a.Kind, a.Target)
			}
			cancel()
		}
		time.Sleep(every)
	}
}
