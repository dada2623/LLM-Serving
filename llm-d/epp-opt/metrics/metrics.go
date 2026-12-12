/*
Copyright 2026 The llm-d Authors.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

// Package metrics exposes the pinned llm-d prediction metric families for EPP-Opt.
package metrics

import (
	"context"
	"errors"
	"fmt"
	"math"
	"strconv"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	compbasemetrics "k8s.io/component-base/metrics"
	"sigs.k8s.io/controller-runtime/pkg/log"

	metricsutil "github.com/llm-d/llm-d-router/pkg/common/observability/metrics"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/scheduling"
	"github.com/llm-d/llm-d-router/pkg/epp/metadata"
	eppmetrics "github.com/llm-d/llm-d-router/pkg/epp/metrics"
)

// FailureReason is a bounded llm-d prediction failure label.
type FailureReason string

const (
	NoFailure                   FailureReason = ""
	FailureRequestError         FailureReason = "request_error"
	FailureNilResponse          FailureReason = "nil_response"
	FailureLengthMismatch       FailureReason = "length_mismatch"
	FailurePredictorUnavailable FailureReason = "predictor_unavailable"
)

// The buckets and family descriptors below come from the pinned Router's
// predictedlatency metrics so EPP-Opt reports on the same scale and labels.
var (
	generalLatencyBuckets = []float64{
		0.005, 0.025, 0.05, 0.1, 0.2, 0.4, 0.6, 0.8, 1.0, 1.25, 1.5, 2, 3, 4, 5, 6,
		8, 10, 15, 20, 30, 45, 60, 120, 180, 240, 300, 360, 480, 600, 900, 1200,
		1800, 2700, 3600,
	}

	tpotBuckets = []float64{
		0.0005, 0.00205, 0.005, 0.01, 0.015, 0.02, 0.025, 0.03, 0.035, 0.04, 0.045, 0.05,
		0.06, 0.08, 0.1, 0.125, 0.15, 0.2, 0.3, 0.4, 0.5, 0.6, 0.8, 1, 1.5, 2, 3, 4.5, 6,
		12, 18, 24, 30, 36, 48, 60, 90, 120, 180, 270, 360,
	}

	predictionLatencyBuckets = []float64{
		0.0001, 0.0005, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0,
	}
)

var (
	llmdInferenceGauges = prometheus.NewGaugeVec(
		prometheus.GaugeOpts{
			Subsystem: eppmetrics.LLMDRouterEndpointPickerSubsystem,
			Name:      "inference_request_metric",
			Help:      metricsutil.HelpMsgWithStability("Consolidated gauge for various inference request metrics including TTFT, TPOT, SLOs, and prediction durations.", compbasemetrics.ALPHA),
		},
		[]string{"plugin_name", "plugin_type", "model_name", "target_model_name", "type"},
	)

	llmdRequestPredictedTTFT = prometheus.NewHistogramVec(
		prometheus.HistogramOpts{
			Subsystem: eppmetrics.LLMDRouterEndpointPickerSubsystem,
			Name:      "request_predicted_ttft_seconds",
			Help:      metricsutil.HelpMsgWithStability("Inference model Predicted TTFT distribution in seconds for each model and target model.", compbasemetrics.ALPHA),
			Buckets:   generalLatencyBuckets,
		},
		[]string{"plugin_name", "plugin_type", "model_name", "target_model_name"},
	)

	llmdRequestTTFTPredictionDuration = prometheus.NewHistogramVec(
		prometheus.HistogramOpts{
			Subsystem: eppmetrics.LLMDRouterEndpointPickerSubsystem,
			Name:      "request_ttft_prediction_duration_seconds",
			Help:      metricsutil.HelpMsgWithStability("Duration taken to generate TTFT predictions in seconds for each model and target model.", compbasemetrics.ALPHA),
			Buckets:   predictionLatencyBuckets,
		},
		[]string{"plugin_name", "plugin_type", "model_name", "target_model_name"},
	)

	llmdRequestPredictedTPOT = prometheus.NewHistogramVec(
		prometheus.HistogramOpts{
			Subsystem: eppmetrics.LLMDRouterEndpointPickerSubsystem,
			Name:      "request_predicted_tpot_seconds",
			Help:      metricsutil.HelpMsgWithStability("Inference model Predicted TPOT distribution in seconds for each model and target model.", compbasemetrics.ALPHA),
			Buckets:   tpotBuckets,
		},
		[]string{"plugin_name", "plugin_type", "model_name", "target_model_name"},
	)

	llmdRequestTPOTPredictionDuration = prometheus.NewHistogramVec(
		prometheus.HistogramOpts{
			Subsystem: eppmetrics.LLMDRouterEndpointPickerSubsystem,
			Name:      "request_tpot_prediction_duration_seconds",
			Help:      metricsutil.HelpMsgWithStability("Duration taken to generate TPOT predictions in seconds for each model and target model.", compbasemetrics.ALPHA),
			Buckets:   predictionLatencyBuckets,
		},
		[]string{"plugin_name", "plugin_type", "model_name", "target_model_name"},
	)

	llmdSloViolationCounter = prometheus.NewCounterVec(
		prometheus.CounterOpts{
			Subsystem: eppmetrics.LLMDRouterEndpointPickerSubsystem,
			Name:      "request_slo_violation_total",
			Help:      metricsutil.HelpMsgWithStability("Counter of SLO violations for each model, target model, and violation type.", compbasemetrics.ALPHA),
		},
		[]string{"plugin_name", "plugin_type", "model_name", "target_model_name", "type"},
	)

	llmdRequestPredictionFailures = prometheus.NewCounterVec(
		prometheus.CounterOpts{
			Subsystem: eppmetrics.LLMDRouterEndpointPickerSubsystem,
			Name:      "request_prediction_failures_total",
			Help:      metricsutil.HelpMsgWithStability("Total number of failed latency prediction attempts by reason.", compbasemetrics.ALPHA),
		},
		[]string{"plugin_name", "plugin_type", "reason"},
	)
)

// Register installs the prediction collectors in the EPP's scrape registry.
func Register(registerer prometheus.Registerer) error {
	if registerer == nil {
		return errors.New("predicted latency metrics registerer is required")
	}
	for _, collector := range []prometheus.Collector{
		llmdInferenceGauges,
		llmdRequestPredictedTTFT,
		llmdRequestTTFTPredictionDuration,
		llmdRequestPredictedTPOT,
		llmdRequestTPOTPredictionDuration,
		llmdSloViolationCounter,
		llmdRequestPredictionFailures,
	} {
		if err := registerer.Register(collector); err != nil {
			var alreadyRegistered prometheus.AlreadyRegisteredError
			if errors.As(err, &alreadyRegistered) && alreadyRegistered.ExistingCollector == collector {
				continue
			}
			return fmt.Errorf("register predicted latency metric: %w", err)
		}
	}
	return nil
}

type requestLabels struct {
	values   []string
	overflow bool
}

func labels(name, pluginType string, req *scheduling.InferenceRequest) requestLabels {
	var incomingModel, targetModel string
	if req != nil {
		targetModel = req.TargetModel
		if req.Body != nil {
			incomingModel = req.Body.Model
		}
	}
	modelLabel, modelOverflow := eppmetrics.BoundModelNameWithOverflow(incomingModel)
	targetLabel, targetOverflow := eppmetrics.BoundModelNameWithOverflow(targetModel)
	return requestLabels{[]string{name, pluginType, modelLabel, targetLabel}, modelOverflow || targetOverflow}
}

func (l requestLabels) gauge(metricType string, value float64) {
	// Gauges cannot share an overflow label because each request would replace
	// another model's last observed value.
	if !l.overflow {
		llmdInferenceGauges.WithLabelValues(append(l.values, metricType)...).Set(value)
	}
}

func (l requestLabels) histogram(ctx context.Context, family *prometheus.HistogramVec, metricType string, seconds float64) {
	metricsutil.ObserveWithTraceExemplar(ctx, family.WithLabelValues(l.values...), seconds)
	l.gauge(metricType, seconds)
}

// RecordPrediction observes a single batch RPC in both upstream duration
// families and records only the estimates for the endpoint path selected by EPP.
// Estimate values are milliseconds. A zero value omits that estimate.
func RecordPrediction(ctx context.Context, name, pluginType string, req *scheduling.InferenceRequest, elapsed time.Duration, ttft, tpot float64, failure FailureReason) {
	l := labels(name, pluginType, req)
	if elapsed >= 0 {
		seconds := elapsed.Seconds()
		l.histogram(ctx, llmdRequestTTFTPredictionDuration, "ttft_prediction_duration", seconds)
		l.histogram(ctx, llmdRequestTPOTPredictionDuration, "tpot_prediction_duration", seconds)
	}
	switch failure {
	case NoFailure:
		if positive(ttft) {
			l.histogram(ctx, llmdRequestPredictedTTFT, "predicted_ttft", ttft/1000)
		}
		if positive(tpot) {
			l.histogram(ctx, llmdRequestPredictedTPOT, "predicted_tpot", tpot/1000)
		}
	case FailureRequestError, FailureNilResponse, FailureLengthMismatch, FailurePredictorUnavailable:
		llmdRequestPredictionFailures.WithLabelValues(name, pluginType, string(failure)).Inc()
	}
}

// RecordResponse observes actual latencies and compares them with the upstream
// millisecond SLO headers. A zero latency omits the corresponding observation.
func RecordResponse(ctx context.Context, name, pluginType string, req *scheduling.InferenceRequest, ttft, tpot float64) {
	if req == nil {
		return
	}
	l := labels(name, pluginType, req)
	l.actual(ctx, req.Headers, "ttft", metadata.TTFTSLOHeaderKey, ttft)
	l.actual(ctx, req.Headers, "tpot", metadata.TPOTSLOHeaderKey, tpot)
}

func (l requestLabels) actual(ctx context.Context, headers map[string]string, metricType, header string, millis float64) {
	if !positive(millis) {
		return
	}
	l.gauge(metricType, millis/1000)
	value, present := metadata.GetLowerCaseHeaderValue(headers, header)
	if !present {
		return
	}
	slo, err := strconv.ParseFloat(value, 64)
	if err != nil || !positive(slo) {
		return
	}
	violation := 0.0
	if millis > slo {
		violation = 1
		llmdSloViolationCounter.WithLabelValues(append(l.values, metricType)...).Inc()
		log.FromContext(ctx).Info("EPP-Opt SLO violation", "type", metricType, "latencyMs", millis, "sloMs", slo)
	}
	l.gauge(metricType+"_slo_violation", violation)
}

func positive(value float64) bool {
	return value > 0 && !math.IsInf(value, 0) && !math.IsNaN(value)
}
