"""Runs one scenario in this process and prints its Metrics as JSON on the last line."""

import argparse
import cProfile
import json
import pstats

from rdflib import Graph

from .harness import count_calls, measure
from .scenarios import SCENARIOS

WARMUP_TRIPLES = 200


def main(argv=None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("scenario", choices=sorted(SCENARIOS))
    parser.add_argument("triples", type=int)
    parser.add_argument("--trace-heap", action="store_true")
    parser.add_argument("--no-warmup", action="store_true", help="time a cold first call, imports and caches included")
    parser.add_argument(
        "--profile", type=int, metavar="TOP", help="print the TOP cumulative-time functions instead of metrics"
    )
    args = parser.parse_args(argv)

    if not args.no_warmup:
        # A separate small instance: the first call pays for imports, plugin
        # loading and caches, which otherwise land in the timed window and
        # flatten the scaling exponent. Scenarios carry state, so the measured
        # instance must not be the one that warmed up.
        SCENARIOS[args.scenario](WARMUP_TRIPLES).run()
    prepared = SCENARIOS[args.scenario](args.triples)
    if args.profile:
        profiler = cProfile.Profile()
        profiler.runcall(prepared.run)
        pstats.Stats(profiler).sort_stats("cumulative").print_stats(args.profile)
        return
    with count_calls([(Graph, "query"), (Graph, "update")]) as sparql:
        metrics = measure(
            args.scenario,
            prepared.run,
            args.triples,
            trace_heap=args.trace_heap,
            latency_samples=lambda: prepared.samples,
        )
    metrics.extra["sparql_calls"] = sparql.count
    metrics.extra["warmup_triples"] = 0 if args.no_warmup else WARMUP_TRIPLES
    if prepared.output_bytes:
        metrics.extra["output_bytes"] = prepared.output_bytes()
    if not args.trace_heap:
        prepared.verify()
    print(json.dumps(metrics.to_dict()))


if __name__ == "__main__":
    main()
