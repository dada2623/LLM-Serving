package handler

import (
	"context"
	"encoding/json"
	"math"

	"github.com/llm-d/llm-d-router/eppopt/model"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/plugin"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/scheduling"
	attrprefix "github.com/llm-d/llm-d-router/pkg/epp/framework/plugins/datalayer/attribute/prefix"
)

const DefaultScorerType = "epp-opt-default-scorer"

type defaultScorer struct{ name string }

var _ scheduling.Scorer = (*defaultScorer)(nil)

func DefaultScorerFactory(name string, _ *json.Decoder, _ plugin.Handle) (plugin.Plugin, error) {
	return &defaultScorer{name: name}, nil
}

func (s *defaultScorer) TypedName() plugin.TypedName {
	return plugin.TypedName{Type: DefaultScorerType, Name: s.name}
}

func (s *defaultScorer) Category() scheduling.ScorerCategory { return scheduling.Balance }

func (s *defaultScorer) Consumes() plugin.DataDependencies {
	return plugin.DataDependencies{
		Required: map[plugin.DataKey]any{attrprefix.PrefixCacheMatchInfoDataKey: attrprefix.PrefixCacheMatchInfo{}},
	}
}

// Score adapts the upstream latency-scorer composite fallback at upstream.rev
// for the default profile, where prediction attributes are unavailable.
func (s *defaultScorer) Score(_ context.Context, _ *scheduling.InferenceRequest, endpoints []scheduling.Endpoint) map[scheduling.Endpoint]float64 {
	scores := make(map[scheduling.Endpoint]float64, len(endpoints))
	maxQueue := 0
	for _, ep := range endpoints {
		scores[ep] = 0
		if metrics := ep.GetMetrics(); metrics != nil && metrics.Updated() {
			maxQueue = max(maxQueue, metrics.WaitingQueueSize)
		}
	}
	for _, ep := range endpoints {
		metrics := ep.GetMetrics()
		if metrics == nil || !metrics.Updated() || !model.ValidKVCacheUsage(metrics.KVCacheUsagePercent) || metrics.WaitingQueueSize < 0 {
			continue
		}
		queue := 1.0
		if maxQueue > 0 {
			queue = float64(maxQueue-metrics.WaitingQueueSize) / float64(maxQueue)
		}
		var prefix float64
		raw, _ := ep.Get(attrprefix.PrefixCacheMatchInfoDataKey)
		if match, ok := raw.(*attrprefix.PrefixCacheMatchInfo); ok && match != nil && match.TotalBlocks() > 0 {
			prefix = float64(match.MatchBlocks()) / float64(match.TotalBlocks())
		}
		const maxScore = 100
		scores[ep] = math.Round(maxScore*((1-metrics.KVCacheUsagePercent)+queue+prefix)/3) / maxScore
	}
	return scores
}
