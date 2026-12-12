package handler

import (
	"context"
	"testing"
	"time"

	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/datalayer"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/scheduling"
	attrprefix "github.com/llm-d/llm-d-router/pkg/epp/framework/plugins/datalayer/attribute/prefix"
)

func TestDefaultScorerUsesUpstreamCompositeWeights(t *testing.T) {
	now := time.Now()
	endpoint := func(at time.Time, kv float64, queue, match int) scheduling.Endpoint {
		ep := scheduling.NewEndpoint(&datalayer.EndpointMetadata{}, &datalayer.Metrics{
			UpdateTime: at, KVCacheUsagePercent: kv, WaitingQueueSize: queue,
		}, nil)
		ep.Put(attrprefix.PrefixCacheMatchInfoDataKey, attrprefix.NewPrefixCacheMatchInfo(match, 10, 1))
		return ep
	}
	idle := endpoint(now, 0.6, 0, 10)
	queued := endpoint(now, 0.1, 4, 4)
	partial := endpoint(now, 0.2, 2, 7)
	unknown := endpoint(time.Time{}, 0, 300, 10)

	scorer := &defaultScorer{name: DefaultScorerType}
	scores := scorer.Score(context.Background(), nil, []scheduling.Endpoint{idle, queued, partial, unknown})
	for ep, want := range map[scheduling.Endpoint]float64{idle: 0.8, queued: 0.43, partial: 0.67, unknown: 0} {
		if got := scores[ep]; got != want {
			t.Fatalf("score for %+v = %v, want %v", ep.GetMetrics(), got, want)
		}
	}
	if got := scorer.Score(context.Background(), nil, []scheduling.Endpoint{idle})[idle]; got != 0.8 {
		t.Fatalf("no queue across the candidates: score = %v, want 0.8", got)
	}
}
