"""Frozen T092–T095 candidates; runtime never reads research output files."""
from copy import deepcopy

VERSION = 'new-methods-v1'
MODELS = {
    'P0': dict(status='fit', markets=1885, observations=9373,
               scale=10.567583391960055, intercept=-0.03215599666690604,
               slope=3.667788943659959, iterations=7, trainUpRate=0.493368700265252,
               trainingMarketWeight=1885, nonnegativeSlope=True, fitCutoffUs=1788278400000000),
    'P1': dict(status='fit', markets=1885, observations=9373,
               scale=1.7792019739944134, intercept=-0.025157070328671077,
               slope=3.3605976185671502, iterations=7, trainUpRate=0.493368700265252,
               trainingMarketWeight=1885, nonnegativeSlope=True, fitCutoffUs=1788278400000000),
}
ORIGINS = {
    'T092': ('20261203T060033465371Z-f8773686', '9e34d9c90133d653a71b0653a9fc4d4aa83179f425026f20b09d5f6b475121e9'),
    'T093': ('20261203T073318889129Z-f052a83a', 'b84b99b968b3dd3846a5aa490395fc4a5bddc1ec259782012c6f3ace678ae862'),
    'T094': ('20261203T094131668241Z-c5a8978b', 'ca98c6c222b0671ef03cb73c7004425c9cdb9d2a7a92c00a0329c9751be2972f'),
    'T095': ('20261203T103816462404Z-71503566', 'ea2684983a60bf4a2992aab7b8d82044a998dd5557874003f69ad4fd4041c7a4'),
}


def _spec(family, number, name, rule, case_id, **parameters):
    run, config_hash = ORIGINS[family]
    return dict(id=f'H{family[1:]}-{number:02}', name=name, group=family,
                mode='NEW', family=family, rule=rule, gapReset=True,
                minRemaining=60, maxRemaining=299, askMin='0', askMax='0.5', strictCap=True,
                definitionVersion=VERSION, maxAgeMs=2000, feeRate='.07',
                quantityStep='.01', priceExclusiveMax='.50',
                executionDeadlineSeconds=60, supportedExport=False,
                origin=dict(experiment=family, runId=run, configHash=config_hash,
                            caseId=case_id, delaysMs=[300, 1000], sizing='martin11'),
                **parameters)


def _registry():
    rows = []
    sequence = ((3, 'last_reverse', '近3局·末局反向'),
                (5, 'last_reverse', '近5局·末局反向'),
                (3, 'alternating_follow', '近3局交替·跟随'),
                (3, 'alternating_reverse', '近3局交替·反向'),
                (5, 'majority_follow', '近5局·多数跟随'),
                (5, 'alternating_follow', '近5局交替·跟随'))
    for i, (k, rule, name) in enumerate(sequence, 1):
        rows.append(_spec('T092', i, name, rule, f'K{k}_{rule}_d300_martin11',
                          lookback=k, coverage='alternating' if rule.startswith('alternating') else 'all',
                          signalLagSeconds=1, decisionMode='first_executable_second'))
    for i, (model, remaining) in enumerate((('P0', 240), ('P1', 240), ('P1', 180)), 1):
        rows.append(_spec('T093', i, f'{model}距离概率·剩余{remaining-1}秒', model,
                          f'{model}_R{remaining}_D300_martin11', checkpoint=remaining,
                          checkpointOffsetSeconds=1, decisionMode='single_checkpoint',
                          model=deepcopy(MODELS[model]), minimumEdge=.05))
    lag = (('follow', 1, 240), ('follow', 1, 180), ('follow', 3, 240),
           ('follow', 3, 120), ('follow', 5, 240), ('reverse', 1, 180),
           ('reverse', 3, 180), ('reverse', 5, 180), ('lag_follow', 1, 240),
           ('lag_follow', 1, 180), ('lag_follow', 3, 120), ('lag_follow', 5, 240),
           ('state_switch', 1, 180), ('state_switch', 3, 180),
           ('state_switch', 5, 180), ('state_switch', 5, 120))
    lag_names = dict(follow='现货跟随', reverse='现货反向', lag_follow='未响应跟随', state_switch='状态切换')
    for i, (rule, window, remaining) in enumerate(lag, 1):
        rows.append(_spec('T094', i, f'{lag_names[rule]}·{window}秒·剩余{remaining-1}秒', rule,
                          f'M08_{rule}_W{window}_R{remaining}_D300_martin11',
                          window=window, checkpoint=remaining, checkpointOffsetSeconds=1,
                          decisionMode='single_checkpoint', minimumMoveBps=.5,
                          quoteResponseMax=.005, stateSigmaBoundary=1.))
    flow = (('quote_all', 1, 180), ('quote_all', 1, 120), ('quote_all', 1, 90),
            ('quote_all', 3, 240), ('quote_all', 3, 120), ('quote_all', 5, 240),
            ('quote_all', 5, 180), ('quote_all', 5, 120), ('quote_common', 1, 120),
            ('quote_common', 1, 90), ('quote_common', 3, 240), ('quote_common', 3, 120),
            ('quote_common', 5, 240), ('quote_common', 5, 180), ('quote_common', 5, 120),
            ('flow_follow', 1, 240), ('flow_follow', 1, 180), ('flow_follow', 1, 90),
            ('flow_follow', 3, 240), ('flow_follow', 5, 240), ('flow_follow', 5, 180),
            ('flow_reverse', 3, 240), ('flow_reverse', 3, 180), ('flow_reverse', 5, 240),
            ('quote_flow', 1, 240), ('quote_flow', 1, 180), ('quote_flow', 1, 90),
            ('quote_flow', 3, 240), ('quote_flow', 3, 120), ('quote_flow', 5, 240),
            ('quote_flow', 5, 120), ('flow_thin', 1, 180), ('flow_thin', 1, 90),
            ('flow_thin', 3, 180), ('quote_flow_thin', 1, 90),
            ('flow_depletion', 1, 240), ('flow_depletion', 1, 180), ('flow_depletion', 3, 240))
    flow_names = dict(quote_all='报价方向', quote_common='报价方向与成交覆盖', flow_follow='成交流跟随',
                      flow_reverse='成交流反向', quote_flow='报价与成交流', flow_thin='成交流与薄盘',
                      quote_flow_thin='报价成交流与薄盘', flow_depletion='成交流与净变薄')
    for i, (rule, window, remaining) in enumerate(flow, 1):
        rows.append(_spec('T095', i, f'{flow_names[rule]}·{window}秒·剩余{remaining-1}秒', rule,
                          f'M07_{rule}_W{window}_R{remaining}_D300_martin11',
                          window=window, checkpoint=remaining, checkpointOffsetSeconds=1,
                          decisionMode='single_checkpoint', minimumQuoteMove=.005,
                          minimumFlowShares=10., minimumFlowImbalance=.6,
                          minimumThinImbalance=.25, minimumDepletion=.25, visibleBand=.03))
    assert len(rows) == len({row['id'] for row in rows}) == 63
    return dict(version=VERSION, strategies=rows)


REGISTRY = _registry()
