package handler

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/llm-d/llm-d-router/eppopt/model"
	"github.com/llm-d/llm-d-router/pkg/common/routing"
	fwkrequest "github.com/llm-d/llm-d-router/pkg/epp/framework/common/request"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/datalayer"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/plugin"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/requesthandling"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/scheduling"
	attrconcurrency "github.com/llm-d/llm-d-router/pkg/epp/framework/plugins/datalayer/attribute/concurrency"
	attrprefix "github.com/llm-d/llm-d-router/pkg/epp/framework/plugins/datalayer/attribute/prefix"
)

func worker(vendor, host string, at time.Time) scheduling.Endpoint {
	update := datalayer.NewScalarSampleUpdate(nil, "worker", at, 0)
	update.Observe(datalayer.ScalarFieldKVCacheUsagePercent, 0)
	ep := scheduling.NewEndpoint(&datalayer.EndpointMetadata{
		ID: datalayer.ID{Name: vendor}, Address: host, Port: "8000",
		Labels: map[string]string{vendorLabel: vendor},
	}, &datalayer.Metrics{UpdateTime: at, ScalarSamples: update.Result()}, nil)
	ep.Put(attrprefix.PrefixCacheMatchInfoDataKey, attrprefix.NewPrefixCacheMatchInfo(0, 1, 576))
	return ep
}

func TestLoadRejectsIndividuallyStaleMetrics(t *testing.T) {
	now := time.Now()
	h := &Handler{config: config{MetricsMaxAgeSeconds: 10}}
	for _, tc := range []struct {
		name      string
		field     datalayer.ScalarField
		age       time.Duration
		valid, kv bool
	}{
		{name: "KV absent", field: datalayer.ScalarFieldWaitingQueueSize, valid: true},
		{name: "observed zero KV", field: datalayer.ScalarFieldKVCacheUsagePercent, valid: true, kv: true},
		{name: "stale KV", field: datalayer.ScalarFieldKVCacheUsagePercent, age: 11 * time.Second},
		{name: "stale waiting queue", field: datalayer.ScalarFieldWaitingQueueSize, age: 11 * time.Second},
		{name: "stale running queue", field: datalayer.ScalarFieldRunningRequestsSize, age: 11 * time.Second},
	} {
		t.Run(tc.name, func(t *testing.T) {
			update := datalayer.NewScalarSampleUpdate(nil, "worker", now.Add(-tc.age), 0)
			update.Observe(tc.field, 0)
			ep := scheduling.NewEndpoint(&datalayer.EndpointMetadata{}, &datalayer.Metrics{
				UpdateTime: now, ScalarSamples: update.Result(),
			}, nil)
			ep.Put(attrprefix.PrefixCacheMatchInfoDataKey, attrprefix.NewPrefixCacheMatchInfo(0, 1, 576))
			got, ok := h.load(ep, 576, now)
			if ok != tc.valid || (got.load.KVCacheUsage != nil) != tc.kv {
				t.Fatalf("load valid=%t, KV present=%t; want valid=%t, KV present=%t", ok, got.load.KVCacheUsage != nil, tc.valid, tc.kv)
			}
		})
	}
}

func TestSelectReverseAndFallback(t *testing.T) {
	predicted := map[string]model.Prediction{
		model.AMD:    {TTFT: 500, TPOT: 25},
		model.NVIDIA: {TTFT: 500, TPOT: 30},
		model.APND:   {TTFT: 1200, TPOT: 27},
		model.NPAD:   {TTFT: 5500, TPOT: 8},
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/predict" {
			t.Error("unexpected prediction path")
			return
		}
		var batch model.Batch
		if err := json.NewDecoder(r.Body).Decode(&batch); err != nil {
			t.Error(err)
			return
		}
		answer := model.Predictions{Version: "test-v1", ByID: make(map[string]model.Prediction)}
		for _, c := range batch.Candidates {
			if p, ok := predicted[c.Features.Route]; ok {
				answer.ByID[c.ID] = p
			}
		}
		_ = json.NewEncoder(w).Encode(answer)
	}))
	defer server.Close()
	h := &Handler{config: config{Model: "m", Runtime: "r", PredictorURL: server.URL, PredictionTimeoutMillis: 50, MetricsMaxAgeSeconds: 5},
		client: server.Client(), verified: map[string]bool{model.APND: true, model.NPAD: true},
		stateKey: plugin.NewDataKey("request", "test"), feedback: make(chan model.Observation, 1)}
	nvidia := worker(model.NVIDIA, "192.0.2.10", time.Now())
	amd := worker(model.AMD, "192.0.2.11", time.Now())
	nvidia.Put(attrconcurrency.InFlightLoadDataKey, &attrconcurrency.InFlightLoad{Requests: 2, Tokens: 900})
	amd.Put(attrconcurrency.InFlightLoadDataKey, &attrconcurrency.InFlightLoad{Requests: 5, Tokens: 200})
	budget := int64(512)
	req := &scheduling.InferenceRequest{RequestID: "req", TargetModel: "m", Headers: map[string]string{},
		Body: &fwkrequest.InferenceRequestBody{MaxOutputTokens: &budget,
			TokenizedRequest: fwkrequest.NewTokenizedRequest([][]uint32{make([]uint32, 1024)})}}
	results := map[string]*scheduling.ProfileRunResult{
		baselineProfile:  {TargetEndpoints: []scheduling.Endpoint{nvidia}},
		candidateProfile: {ScoredCandidates: []scheduling.ScoredEndpoint{{Endpoint: amd}, {Endpoint: nvidia}}},
	}

	check := func(decode, prefill scheduling.Endpoint) {
		t.Helper()
		result, err := h.ProcessResults(context.Background(), req, results)
		if err != nil {
			t.Fatal(err)
		}
		req.SchedulingResult = result
		if result.PrimaryEndpoint() != decode || result.ProfileResults[prefillProfile].FirstEndpoint() != prefill {
			t.Fatalf("unexpected scheduling result %+v", result)
		}
		if err := h.PreRequest(context.Background(), req, result); err != nil {
			t.Fatal(err)
		}
		if prefill != nil && (req.Headers[model.DecodeHeader] != address(decode) || req.Headers[routing.PrefillEndpointHeader] != address(prefill)) {
			t.Fatalf("unexpected execution headers: %v", req.Headers)
		}
		if prefill == nil && (req.Headers[model.DecodeHeader] != "" || req.Headers[routing.PrefillEndpointHeader] != "") {
			t.Fatalf("stale execution headers: %v", req.Headers)
		}
	}
	check(amd, nvidia)
	// Later producer changes must not affect the feature snapshot in feedback.
	nvidia.Put(attrconcurrency.InFlightLoadDataKey, &attrconcurrency.InFlightLoad{Requests: 12, Tokens: 1400})

	start := time.Now()
	resp := &requesthandling.Response{
		Headers: map[string]string{":status": "200"}, EndOfStream: true, Streaming: true, TerminationCause: requesthandling.TerminationCauseNatural,
		Usage: fwkrequest.Usage{CompletionTokens: 21}, ReceivedTimestamp: start,
		GeneratedTokenTimestamp: start.Add(4 * time.Second), CompleteTimestamp: start.Add(5 * time.Second),
	}
	h.ResponseBody(context.Background(), req, resp, amd.GetMetadata())
	if len(h.feedback) != 0 {
		t.Fatal("unconfirmed split produced a training label")
	}
	resp.Headers[model.ExecutedHeader] = address(nvidia) + "," + address(amd)
	h.ResponseBody(context.Background(), req, resp, amd.GetMetadata())
	select {
	case o := <-h.feedback:
		if o.Features.Route != model.NPAD || o.Output != 21 || o.TTFT != 4000 || o.E2E != 5000 || o.Version != "test-v1" {
			t.Fatalf("unexpected training observation: %+v", o)
		}
		f := o.Features
		if f.InFlight != 5 || f.Prefill.TokensInFlight == nil || *f.Prefill.TokensInFlight != 900 ||
			f.Decode.TokensInFlight == nil || *f.Decode.TokensInFlight != 200 ||
			f.Prefill.KVCacheUsage == nil || *f.Prefill.KVCacheUsage != 0 {
			t.Fatalf("unexpected request-time endpoint features: %+v", f)
		}
	default:
		t.Fatal("confirmed split produced no training label")
	}

	delete(h.verified, model.NPAD)
	predicted[model.APND] = model.Prediction{TTFT: 1200, TPOT: 10}
	check(nvidia, amd)
	delete(predicted, model.APND)
	check(amd, nil)
	delete(predicted, model.NVIDIA)
	check(nvidia, nil)
	server.Close()
	check(nvidia, nil)
}

type predictionTransport func(*http.Request) (*http.Response, error)

func (f predictionTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestPredictionFallbackKeepsDefaultEndpoint(t *testing.T) {
	for _, tc := range []struct {
		name                  string
		budget                int64
		baseline, alternative *model.Prediction
		stale, timeout        bool
		wantCalls             int
	}{
		{name: "missing output limit"},
		{name: "stale baseline features", budget: 10, stale: true},
		{name: "prediction deadline", budget: 10, timeout: true, wantCalls: 1},
		{name: "missing baseline prediction", budget: 10, wantCalls: 1},
		{name: "invalid baseline TTFT", budget: 10, wantCalls: 1, baseline: &model.Prediction{TPOT: 10}},
		{name: "invalid baseline TPOT", budget: 10, wantCalls: 1, baseline: &model.Prediction{TTFT: 100, TPOT: -1}},
		{name: "invalid alternate estimate", budget: 10, wantCalls: 1,
			baseline: &model.Prediction{TTFT: 100, TPOT: 5}, alternative: &model.Prediction{TTFT: 1}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			now := time.Now()
			baselineTime := now
			if tc.stale {
				baselineTime = now.Add(-time.Minute)
			}
			baseline := worker(model.NVIDIA, "192.0.2.10", baselineTime)
			alternate := worker(model.AMD, "192.0.2.11", now)
			body := &fwkrequest.InferenceRequestBody{TokenizedRequest: fwkrequest.NewTokenizedRequest([][]uint32{{1}})}
			if tc.budget > 0 {
				body.MaxOutputTokens = &tc.budget
			}
			req := &scheduling.InferenceRequest{RequestID: "req", TargetModel: "m", Body: body}
			results := map[string]*scheduling.ProfileRunResult{
				baselineProfile:  {TargetEndpoints: []scheduling.Endpoint{baseline}},
				candidateProfile: {ScoredCandidates: []scheduling.ScoredEndpoint{{Endpoint: alternate}}},
			}
			calls := 0
			h := &Handler{config: config{Model: "m", Runtime: "r", PredictorURL: "http://predictor", PredictionTimeoutMillis: 35, MetricsMaxAgeSeconds: 10},
				stateKey: plugin.NewDataKey("request", "test"), client: &http.Client{Transport: predictionTransport(func(r *http.Request) (*http.Response, error) {
					calls++
					if tc.timeout {
						<-r.Context().Done()
						return nil, r.Context().Err()
					}
					var batch model.Batch
					if err := json.NewDecoder(r.Body).Decode(&batch); err != nil {
						return nil, err
					}
					answer := model.Predictions{ByID: map[string]model.Prediction{}}
					alternative := model.Prediction{TTFT: 1, TPOT: 1}
					if tc.alternative != nil {
						alternative = *tc.alternative
					}
					for _, candidate := range batch.Candidates {
						if candidate.Features.Route == model.AMD {
							answer.ByID[candidate.ID] = alternative
						} else if tc.baseline != nil {
							answer.ByID[candidate.ID] = *tc.baseline
						}
					}
					data, err := json.Marshal(answer)
					if err != nil {
						return nil, err
					}
					return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(bytes.NewReader(data))}, nil
				})}}
			result, err := h.ProcessResults(context.Background(), req, results)
			if err != nil {
				t.Fatal(err)
			}
			if result.PrimaryEndpoint() != baseline || result.ProfileResults[prefillProfile].FirstEndpoint() != nil || calls != tc.wantCalls {
				t.Fatalf("result=%+v; predict calls=%d, want=%d", result, calls, tc.wantCalls)
			}
		})
	}
}
