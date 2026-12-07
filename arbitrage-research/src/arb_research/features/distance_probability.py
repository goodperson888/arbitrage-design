"""Causal distance features and a small training-only monotone calibration."""
from __future__ import annotations

from bisect import bisect_right
from collections import deque
import math

from . import MINUTE, SECOND
from .supertrend import build_supertrend
from ..data_access.alignment import cross_at

CHECKPOINTS = (240, 180, 120, 90, 60, 30)
TRADE_CHECKPOINTS = CHECKPOINTS[:4]


class FeatureTape:
    def __init__(self, bars):
        self.opens = {b['open_us']: b['open'] for b in bars}
        self.times, self.values = build_supertrend(bars, 1, 14, 3.)
        previous, returns = None, deque(maxlen=60)
        for bar, value in zip(bars, self.values):
            if previous is None or bar['open_us'] != previous['end_us']:
                previous = None
                returns.clear()
            if previous is not None:
                returns.append(math.log(bar['close'] / previous['close']))
            value['sigma60'] = (math.sqrt(math.fsum(x*x for x in returns) / 60)
                                if len(returns) == 60 else None)
            previous = bar

    def point(self, case, at, crosses, times):
        if at < case['startUs'] + SECOND or at >= case['endUs']:
            return None
        cross = cross_at(crosses, times, at)
        anchor = self.opens.get(case['startUs'])
        if cross is None or anchor is None or not all(math.isfinite(x) and x > 0 for x in (anchor, cross[2])):
            return None
        index = bisect_right(self.times, at - SECOND) - 1
        indicator = self.values[index] if index >= 0 else None
        if indicator is not None and not 0 <= at - indicator['barEndUs'] < MINUTE:
            indicator = None
        remaining = (case['endUs'] - at) / SECOND
        root_time = math.sqrt(remaining / 60)
        distance = math.log(cross[2] / anchor)
        atr = indicator['atr'] if indicator else None
        sigma = indicator['sigma60'] if indicator else None
        sigma = sigma if sigma is not None and sigma > 0 else None
        return dict(atUs=at, remaining=remaining, spot=cross[2], anchor=anchor,
                    recordedAnchor=cross[3], recordedAnchorOffsetBps=10000*math.log(cross[3]/anchor),
                    spotReceivedUs=cross[0], spotSourceUs=cross[1], distanceBps=10000*distance,
                    xDistance=10000*distance/root_time,
                    xSigma=max(-8., min(8., distance/(sigma*root_time))) if sigma else None,
                    distanceAtr=(cross[2]-anchor)/(atr*root_time) if atr and atr > 0 else None,
                    sigma60=sigma, atr=atr,
                    indicatorEndUs=indicator['barEndUs'] if indicator else None,
                    indicatorAvailableUs=indicator['barEndUs']+SECOND if indicator else None)


def sigmoid(score):
    return 1/(1+math.exp(-max(-30., min(30., score))))


def fit_logistic(samples, *, minimum_markets=100):
    """Samples: (feature, official_up, market_weight, market_id)."""
    n = len({row[3] for row in samples})
    if n < minimum_markets:
        return dict(status='insufficient_train_markets', markets=n, observations=len(samples))
    total = math.fsum(row[2] for row in samples)
    scale = math.sqrt(math.fsum(x*x*w for x, _, w, _ in samples)/total)
    if not math.isfinite(scale) or scale <= 0:
        return dict(status='zero_train_scale', markets=n, observations=len(samples))
    values = [(x/scale, float(y), w) for x, y, w, _ in samples]
    beta = [0., 1.]
    for iteration in range(60):
        g0, g1 = .01*beta[0], beta[1]
        h00, h01, h11 = .01, 0., 1.
        for x, y, w in values:
            p = sigmoid(beta[0]+beta[1]*x)
            residual, variance = w*(p-y), w*p*(1-p)
            g0 += residual
            g1 += residual*x
            h00 += variance
            h01 += variance*x
            h11 += variance*x*x
        determinant = h00*h11-h01*h01
        delta = ((h11*g0-h01*g1)/determinant, (h00*g1-h01*g0)/determinant)
        updated = [beta[0]-delta[0], max(0., beta[1]-delta[1])]
        if not all(math.isfinite(x) for x in updated):
            raise ValueError('概率拟合出现非有限数')
        change = max(abs(a-b) for a, b in zip(beta, updated))
        beta = updated
        if change < 1e-8:
            break
    return dict(status='fit', markets=n, observations=len(samples), scale=scale,
                intercept=beta[0], slope=beta[1], iterations=iteration+1,
                trainUpRate=math.fsum(y*w for _, y, w in values)/total,
                trainingMarketWeight=total, nonnegativeSlope=True)


def predict(model, value):
    if model['status'] != 'fit' or value is None:
        return None
    return sigmoid(model['intercept']+model['slope']*value/model['scale'])
