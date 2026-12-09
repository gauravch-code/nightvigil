package main

import (
	"testing"
	"time"
)

var (
	t0  = time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	api = Target{"shop", "api"}
	cfg = Config{Threshold: 85, Sustained: 2, OOMCount: 2, OOMWindow: 10 * time.Minute, Pending: 90 * time.Second,
		Unready: 120 * time.Second}
)

func at(s int) time.Time { return t0.Add(time.Duration(s) * time.Second) }

func use(pct int64, read time.Time) Sample {
	return Sample{Target: api, PodUID: "p1", Container: "app", UsageBytes: pct, LimitBytes: 100, MetricsWindow: read}
}

func oom(pod string, restarts int32, when time.Time) Sample {
	return Sample{Target: api, PodUID: pod, Container: "app", Restarts: restarts, LastOOM: true, LastFinished: when}
}

func kinds(a []Alert) []string {
	out := []string{}
	for _, x := range a {
		out = append(out, x.Kind)
	}
	return out
}

func want(t *testing.T, got []Alert, exp ...string) {
	t.Helper()
	g := kinds(got)
	if len(g) != len(exp) {
		t.Fatalf("got %v, want %v", g, exp)
	}
	for i := range g {
		if g[i] != exp[i] {
			t.Fatalf("got %v, want %v", g, exp)
		}
	}
}

func TestOneHighReadingIsABlip(t *testing.T) {
	d := NewDetector(cfg)
	want(t, d.Evaluate(at(0), []Sample{use(95, at(0))}))
	want(t, d.Evaluate(at(15), []Sample{use(40, at(15))}))
	want(t, d.Evaluate(at(30), []Sample{use(95, at(30))}))
}

func TestSustainedPressureAlerts(t *testing.T) {
	d := NewDetector(cfg)
	d.Evaluate(at(0), []Sample{use(95, at(0))})
	got := d.Evaluate(at(15), []Sample{use(96, at(15))})
	want(t, got, MemoryPressure)
	if got[0].Percent == nil || *got[0].Percent != 96 || got[0].Target != api {
		t.Fatalf("wrong alert %+v", got[0])
	}
}

func TestSameReadingDoesNotCountTwice(t *testing.T) {
	d := NewDetector(cfg)
	for i := 0; i < 5; i++ {
		want(t, d.Evaluate(at(i*5), []Sample{use(95, at(0))}))
	}
}

func TestNoLimitOrNoMetricsIsSilent(t *testing.T) {
	d := NewDetector(cfg)
	for i := 0; i < 4; i++ {
		s := use(95, at(i*15))
		s.LimitBytes = 0
		want(t, d.Evaluate(at(i*15), []Sample{s}))
		s = use(0, at(i*15))
		want(t, d.Evaluate(at(i*15), []Sample{s}))
	}
}

func TestSingleOOMIsNotAPattern(t *testing.T) {
	d := NewDetector(cfg)
	want(t, d.Evaluate(at(0), []Sample{oom("p1", 1, at(0))}))
	want(t, d.Evaluate(at(5), []Sample{oom("p1", 1, at(0))})) // still the same kill
}

func TestRepeatedOOMAlerts(t *testing.T) {
	d := NewDetector(cfg)
	d.Evaluate(at(0), []Sample{oom("p1", 1, at(0))})
	want(t, d.Evaluate(at(60), []Sample{oom("p1", 2, at(59))}), OOMKilled)
}

func TestOOMsAcrossReplacedPodsCount(t *testing.T) {
	d := NewDetector(cfg)
	d.Evaluate(at(0), []Sample{oom("p1", 1, at(0))})
	want(t, d.Evaluate(at(60), []Sample{oom("p2", 1, at(59))}), OOMKilled)
}

func TestOldOOMsAreForgotten(t *testing.T) {
	d := NewDetector(cfg)
	d.Evaluate(at(0), []Sample{oom("p1", 1, at(0))})
	want(t, d.Evaluate(at(1200), []Sample{oom("p1", 2, at(1199))}))
}

func TestDetectorRestartIgnoresAncientHistory(t *testing.T) {
	d := NewDetector(cfg)
	want(t, d.Evaluate(at(86400), []Sample{oom("p1", 9, at(0))}))
	want(t, d.Evaluate(at(86410), []Sample{oom("p1", 10, at(86409))}))
}

func TestCrashLoopWithoutOOM(t *testing.T) {
	d := NewDetector(cfg)
	s := Sample{Target: api, PodUID: "p1", Container: "app", Restarts: 3, BackOff: true, LastFinished: at(0)}
	want(t, d.Evaluate(at(1), []Sample{s}), CrashLoop)
}

func TestOneAlertPerContainerMostSeriousWins(t *testing.T) {
	d := NewDetector(cfg)
	d.Evaluate(at(0), []Sample{oom("p1", 1, at(0)), use(95, at(0))})
	crash := Sample{Target: api, PodUID: "p3", Container: "app", Restarts: 1, BackOff: true, LastFinished: at(59)}
	p4 := use(95, at(60))
	p4.PodUID = "p4"
	want(t, d.Evaluate(at(60), []Sample{crash, p4, oom("p1", 2, at(59))}), OOMKilled)
}

func TestMemoryIsBounded(t *testing.T) {
	d := NewDetector(cfg)
	for i := 0; i < 500; i++ {
		s := use(10, at(i*60))
		s.PodUID = at(i).String()
		d.Evaluate(at(i*60), []Sample{s})
	}
	if len(d.mem) > 20 {
		t.Fatalf("kept %d dead pods", len(d.mem))
	}
}

func TestSignatureMatchesController(t *testing.T) {
	// python: sign("s"*16, "1700000000", b'{"a":1}')
	got := sign("ssssssssssssssss", "1700000000", []byte(`{"a":1}`))
	if got != goldenSignature {
		t.Fatalf("got %s", got)
	}
}

func waiting(why string) Sample {
	return Sample{Target: api, PodUID: "p1", Container: "app", Waiting: why}
}

func TestBadImageNeedsTwoChecksInARow(t *testing.T) {
	d := NewDetector(cfg)
	want(t, d.Evaluate(at(0), []Sample{waiting("ImagePullBackOff")}))
	got := d.Evaluate(at(10), []Sample{waiting("ImagePullBackOff")})
	want(t, got, ImagePull)
	if got[0].Reason != "ImagePullBackOff" {
		t.Fatalf("reason not passed on: %+v", got[0])
	}
}

func TestAPullThatRecoversIsIgnored(t *testing.T) {
	d := NewDetector(cfg)
	want(t, d.Evaluate(at(0), []Sample{waiting("ImagePullBackOff")}))
	want(t, d.Evaluate(at(10), []Sample{waiting("ContainerCreating")}))
	want(t, d.Evaluate(at(20), []Sample{waiting("ImagePullBackOff")}))
}

func TestMissingConfigIsAConfigError(t *testing.T) {
	d := NewDetector(cfg)
	d.Evaluate(at(0), []Sample{waiting("CreateContainerConfigError")})
	want(t, d.Evaluate(at(10), []Sample{waiting("CreateContainerConfigError")}), ConfigError)
}

func TestUnschedulableOnlyAfterTheGracePeriod(t *testing.T) {
	d := NewDetector(cfg)
	s := Sample{Target: api, PodUID: "p9", Container: "app", Unschedulable: at(0)}
	want(t, d.Evaluate(at(30), []Sample{s}))
	want(t, d.Evaluate(at(95), []Sample{s}), Unschedulable)
}

func TestStuckRolloutAlerts(t *testing.T) {
	d := NewDetector(cfg)
	want(t, d.Evaluate(at(0), []Sample{{Target: api, PodUID: "deployment/u", Container: "app", RolloutStuck: true}}),
		RolloutStuck)
}

func TestMostSeriousKindWinsPerContainer(t *testing.T) {
	d := NewDetector(cfg)
	stuck := Sample{Target: api, PodUID: "deployment/u", Container: "app", RolloutStuck: true}
	d.Evaluate(at(0), []Sample{waiting("ImagePullBackOff"), stuck})
	want(t, d.Evaluate(at(10), []Sample{waiting("ImagePullBackOff"), stuck}), ImagePull)
}

func TestUnreadyOnlyAfterItLasts(t *testing.T) {
	d := NewDetector(cfg)
	s := Sample{Target: api, PodUID: "p1", Container: "app", Unready: at(0)}
	want(t, d.Evaluate(at(60), []Sample{s}))
	want(t, d.Evaluate(at(125), []Sample{s}), NotReady)
}

func TestACrashBeatsUnready(t *testing.T) {
	d := NewDetector(cfg)
	s := Sample{Target: api, PodUID: "p1", Container: "app", Unready: at(0), BackOff: true, Restarts: 3}
	want(t, d.Evaluate(at(200), []Sample{s}), CrashLoop)
}
