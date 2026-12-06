package handler

import (
	"context"
	"encoding/json"
	"net"
	"strings"
	"testing"
	"time"

	"google.golang.org/grpc/peer"

	"github.com/llm-d/llm-d-router/eppopt/model"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/datalayer"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/plugin"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/scheduling"
	attrconcurrency "github.com/llm-d/llm-d-router/pkg/epp/framework/plugins/datalayer/attribute/concurrency"
)

func TestCalibrationUtilizationFilter(t *testing.T) {
	ctx := context.Background()
	local := peer.NewContext(ctx, &peer.Peer{Addr: &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1)}})
	remote := peer.NewContext(ctx, &peer.Peer{Addr: &net.TCPAddr{IP: net.IPv4(192, 0, 2, 1)}})
	created, err := CalibrationUtilizationFactory(CalibrationUtilizationType,
		json.NewDecoder(strings.NewReader(`{"queueDepthThreshold":40}`)), plugin.NewEppHandle(ctx, nil))
	if err != nil {
		t.Fatal(err)
	}
	detector := created.(*calibrationUtilization)
	for _, tc := range []struct {
		name       string
		ctx        context.Context
		route      string
		inFlight   int64
		metricsAge time.Duration
		kvUsage    float64
		wantAMD    bool
	}{
		{name: "ordinary request", ctx: local, inFlight: 5},
		{name: "remote header", ctx: remote, route: model.AMD, inFlight: 5},
		{name: "unknown route", ctx: local, route: "unknown", inFlight: 5},
		{name: "fixed route", ctx: local, route: model.AMD, inFlight: 5, wantAMD: true},
		{name: "fixed route at new limit", ctx: local, route: model.AMD, inFlight: 40},
		{name: "stale metrics", ctx: local, route: model.AMD, inFlight: 5, metricsAge: time.Second},
		{name: "KV pressure", ctx: local, route: model.AMD, inFlight: 5, kvUsage: 0.9},
	} {
		t.Run(tc.name, func(t *testing.T) {
			now := time.Now()
			amd := scheduling.NewEndpoint(worker(model.AMD, "192.0.2.10", now).GetMetadata(),
				&datalayer.Metrics{UpdateTime: now.Add(-tc.metricsAge), KVCacheUsagePercent: tc.kvUsage}, nil)
			amd.Put(attrconcurrency.InFlightLoadDataKey, &attrconcurrency.InFlightLoad{Requests: tc.inFlight})
			nvidia := worker(model.NVIDIA, "192.0.2.11", now)
			req := &scheduling.InferenceRequest{Headers: map[string]string{calibrationHeader: tc.route}}
			got := detector.Filter(tc.ctx, req, []scheduling.Endpoint{amd, nvidia})
			if tc.wantAMD {
				if len(got) != 2 || got[0] != amd || got[1] != nvidia {
					t.Fatalf("want both endpoints, got %v", got)
				}
				amdServer := datalayer.NewEndpoint(amd.GetMetadata(), amd.GetMetrics())
				amdServer.GetAttributes().Put(attrconcurrency.InFlightLoadDataKey, &attrconcurrency.InFlightLoad{Requests: tc.inFlight})
				nvidiaServer := datalayer.NewEndpoint(nvidia.GetMetadata(), nvidia.GetMetrics())
				if pressure := detector.Saturation(tc.ctx, []datalayer.Endpoint{amdServer, nvidiaServer}); pressure != 0.5 {
					t.Fatalf("want default pool saturation 0.5, got %v", pressure)
				}
			} else if len(got) != 1 || got[0] != nvidia {
				t.Fatalf("want only the idle NVIDIA endpoint, got %v", got)
			}
		})
	}
}
