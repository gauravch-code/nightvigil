package main

import (
	"fmt"
	"time"
)

// Kinds match the controller's AlertKind.
const (
	MemoryPressure = "memory_pressure"
	OOMKilled      = "oom_killed"
	CrashLoop      = "crash_loop"
	ImagePull      = "image_pull"
	ConfigError    = "config_error"
	Unschedulable  = "unschedulable"
	RolloutStuck   = "rollout_stuck"
	NotReady       = "not_ready"
)

// waitingKinds: container waiting reasons that mean "this will not start on its own".
var waitingKinds = map[string]string{
	"ImagePullBackOff": ImagePull, "InvalidImageName": ImagePull, "ErrImageNeverPull": ImagePull,
	"CreateContainerConfigError": ConfigError, "CreateContainerError": ConfigError,
}

type Target struct {
	Namespace  string `json:"namespace"`
	Deployment string `json:"deployment"`
}

type Alert struct {
	Target    Target   `json:"target"`
	Container string   `json:"container"`
	Kind      string   `json:"kind"`
	Percent   *float64 `json:"percent,omitempty"`
	Reason    string   `json:"reason,omitempty"` // Kubernetes' own reason word, e.g. ImagePullBackOff
}

// Sample is what we know about one container of one pod at one moment.
type Sample struct {
	Target        Target
	PodUID        string
	Container     string
	Restarts      int32
	LastOOM       bool      // the last termination was an OOM kill
	LastFinished  time.Time // when that termination happened
	BackOff       bool      // currently in CrashLoopBackOff
	UsageBytes    int64     // 0 when there are no metrics
	LimitBytes    int64     // 0 when there is no limit
	MetricsWindow time.Time // timestamp of the metric; the same reading must not count twice
	Waiting       string    // why the container is not running, e.g. ImagePullBackOff
	Unschedulable time.Time // the scheduler has refused the pod since then (zero = schedulable)
	RolloutStuck  bool      // the deployment passed its progress deadline
	Unready       time.Time // running but not ready, continuously since then (zero = ready or not running)
}

type Config struct {
	Threshold float64       // percent of the limit
	Sustained int           // distinct metric readings above the threshold
	OOMCount  int           // OOM kills inside the window; a single spike is not a pattern
	OOMWindow time.Duration // how far back OOM kills count
	Pending   time.Duration // how long a pod may wait for a node before it counts
	Unready   time.Duration // how long a running container may stay unready before it counts
}

type memory struct {
	seen      bool
	restarts  int32
	high      int
	lastRead  time.Time
	lastVisit time.Time
	waiting   int // consecutive checks stuck in the same waiting reason
	waitWhy   string
}

// Detector turns samples into alerts. It keeps only what it needs to tell a pattern from a blip.
type Detector struct {
	cfg  Config
	mem  map[string]*memory
	ooms map[string][]time.Time // per deployment+container, so pod replacement does not lose history
}

func NewDetector(c Config) *Detector {
	return &Detector{cfg: c, mem: map[string]*memory{}, ooms: map[string][]time.Time{}}
}

func (d *Detector) Evaluate(now time.Time, samples []Sample) []Alert {
	best := map[string]Alert{} // one alert per deployment+container, most serious wins
	for _, s := range samples {
		key := s.PodUID + "/" + s.Container
		group := fmt.Sprintf("%s/%s/%s", s.Target.Namespace, s.Target.Deployment, s.Container)
		m := d.mem[key]
		if m == nil {
			m = &memory{}
			d.mem[key] = m
		}
		m.lastVisit = now

		fresh := s.Restarts > m.restarts && (m.seen || now.Sub(s.LastFinished) <= d.cfg.OOMWindow)
		if fresh && s.LastOOM {
			d.ooms[group] = append(d.ooms[group], s.LastFinished)
		}
		m.seen, m.restarts = true, s.Restarts
		d.ooms[group] = keepAfter(d.ooms[group], now.Add(-d.cfg.OOMWindow))

		raise := func(kind, reason string, pct *float64) {
			if cur, ok := best[group]; !ok || rank(kind) > rank(cur.Kind) {
				best[group] = Alert{Target: s.Target, Container: s.Container, Kind: kind, Percent: pct, Reason: reason}
			}
		}
		switch {
		case s.LastOOM && len(d.ooms[group]) >= d.cfg.OOMCount:
			raise(OOMKilled, "OOMKilled", nil)
		case s.BackOff && !s.LastOOM:
			raise(CrashLoop, "CrashLoopBackOff", nil)
		}
		// waiting reasons must be seen on two checks in a row: a registry hiccup or a Secret created a
		// moment later fixes itself
		if kind, ok := waitingKinds[s.Waiting]; ok {
			if m.waitWhy == s.Waiting {
				m.waiting++
			} else {
				m.waitWhy, m.waiting = s.Waiting, 1
			}
			if m.waiting >= 2 {
				raise(kind, s.Waiting, nil)
			}
		} else {
			m.waitWhy, m.waiting = "", 0
		}
		if !s.Unschedulable.IsZero() && now.Sub(s.Unschedulable) >= d.cfg.Pending {
			raise(Unschedulable, "Unschedulable", nil)
		}
		if !s.Unready.IsZero() && now.Sub(s.Unready) >= d.cfg.Unready {
			raise(NotReady, "NotReady", nil)
		}
		if s.RolloutStuck {
			raise(RolloutStuck, "ProgressDeadlineExceeded", nil)
		}
		if s.LimitBytes > 0 && s.UsageBytes > 0 && s.MetricsWindow.After(m.lastRead) {
			m.lastRead = s.MetricsWindow
			pct := float64(s.UsageBytes) / float64(s.LimitBytes) * 100
			if pct >= d.cfg.Threshold {
				m.high++
			} else {
				m.high = 0
			}
			if m.high >= d.cfg.Sustained {
				raise(MemoryPressure, "", &pct)
			}
		}
	}
	for k, m := range d.mem {
		if now.Sub(m.lastVisit) > 15*time.Minute {
			delete(d.mem, k)
		}
	}
	for g, ts := range d.ooms {
		if len(keepAfter(ts, now.Add(-d.cfg.OOMWindow))) == 0 {
			delete(d.ooms, g)
		}
	}
	out := make([]Alert, 0, len(best))
	for _, a := range best {
		out = append(out, a)
	}
	return out
}

func rank(kind string) int {
	return map[string]int{NotReady: 1, MemoryPressure: 2, RolloutStuck: 3, Unschedulable: 4, CrashLoop: 5,
		ConfigError: 6, ImagePull: 7, OOMKilled: 8}[kind]
}

func keepAfter(ts []time.Time, cut time.Time) []time.Time {
	var out []time.Time
	for _, t := range ts {
		if t.After(cut) {
			out = append(out, t)
		}
	}
	return out
}
