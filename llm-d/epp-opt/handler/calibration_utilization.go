package handler

import (
	"context"
	"encoding/json"
	"errors"
	"strings"

	"github.com/llm-d/llm-d-router/eppopt/model"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/flowcontrol"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/plugin"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/scheduling"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/plugins/flowcontrol/saturationdetector/utilization"
)

const CalibrationUtilizationType = "epp-opt-calibration-utilization-detector"

// This detector is installed by the renderer only when calibration ports are
// enabled. Pool backpressure and ordinary routing use the upstream defaults.
type calibrationUtilization struct {
	*utilization.Detector
	fixed *utilization.Detector
}

var (
	_ flowcontrol.SaturationDetector = (*calibrationUtilization)(nil)
	_ scheduling.Filter              = (*calibrationUtilization)(nil)
)

func CalibrationUtilizationFactory(name string, params *json.Decoder, handle plugin.Handle) (plugin.Plugin, error) {
	if params == nil {
		return nil, errors.New("calibration utilization detector requires queueDepthThreshold")
	}
	var config struct {
		QueueDepthThreshold int `json:"queueDepthThreshold"`
	}
	params.DisallowUnknownFields()
	if err := params.Decode(&config); err != nil {
		return nil, err
	}
	if config.QueueDepthThreshold < utilization.DefaultQueueDepthThreshold {
		return nil, errors.New("calibration queueDepthThreshold must be at least the default queue threshold")
	}
	normal, err := utilization.UtilizationDetectorFactory(name, nil, handle)
	if err != nil {
		return nil, err
	}
	raw, err := json.Marshal(config)
	if err != nil {
		return nil, err
	}
	fixed, err := utilization.UtilizationDetectorFactory(name+"-fixed", json.NewDecoder(strings.NewReader(string(raw))), handle)
	if err != nil {
		return nil, err
	}
	return &calibrationUtilization{Detector: normal.(*utilization.Detector), fixed: fixed.(*utilization.Detector)}, nil
}

func (d *calibrationUtilization) TypedName() plugin.TypedName {
	return plugin.TypedName{Type: CalibrationUtilizationType, Name: d.Detector.TypedName().Name}
}

func (d *calibrationUtilization) Filter(ctx context.Context, req *scheduling.InferenceRequest, endpoints []scheduling.Endpoint) []scheduling.Endpoint {
	switch localCalibrationRoute(ctx, req) {
	case model.AMD, model.NVIDIA, model.APND, model.NPAD:
		return d.fixed.Filter(ctx, req, endpoints)
	default:
		return d.Detector.Filter(ctx, req, endpoints)
	}
}
