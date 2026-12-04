"""Cooperative batching of independent, side-effect-free force evaluations."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Hashable, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass(frozen=True, slots=True)
class ForceRequest:
    """A pure inference row. Equal keys promise an interchangeable evaluator.

    The evaluator accepts the payloads of compatible requests in order and
    returns one finite two-component force per payload in bearing-local units.
    Input preparation and publication remain the responsibility of each owner.
    """

    key: Hashable
    evaluate: Callable[[list[Any]], Any]
    payload: Any


def _evaluate_group(entries, responses):
    try:
        forces = np.asarray(entries[0][2].evaluate([r.payload for _, _, r in entries]))
        if forces.shape != (len(entries), 2) or not np.isfinite(forces).all():
            raise ValueError("batch evaluator must return finite forces of shape (rows, 2)")
        for (owner, index, _), force in zip(entries, forces):
            responses[owner][index] = force
    except Exception as exc:
        # Only pure network evaluations can be retried. Isolate bad inputs
        # without resampling a controller or publishing another commit.
        if len(entries) == 1:
            owner, index, _ = entries[0]
            responses[owner][index] = exc
        else:
            middle = len(entries) // 2
            _evaluate_group(entries[:middle], responses)
            _evaluate_group(entries[middle:], responses)


def _resolve(pending):
    groups = defaultdict(list)
    responses = {}
    for owner, requests in pending.items():
        responses[owner] = [None] * len(requests)
        for index, request in enumerate(requests):
            groups[request.key].append((owner, index, request))
    for entries in groups.values():
        _evaluate_group(entries, responses)
    return responses


def drive_force_batch(flows: Sequence) -> list:
    """Drive independent integration flows, returning values or per-row exceptions."""
    active = dict(enumerate(flows))
    results = [None] * len(flows)
    responses = {}
    while active:
        waiting = {}
        for owner, flow in active.items():
            try:
                requests = flow.send(responses.get(owner))
            except StopIteration as done:
                results[owner] = done.value
                continue
            except Exception as exc:
                results[owner] = exc
                continue
            waiting[owner] = requests
        active = {owner: active[owner] for owner in waiting}
        responses = _resolve(waiting)
    return results


def drive_one(flow):
    """Drive a single simulation, preserving its exception semantics."""
    response = None
    while True:
        try:
            requests = flow.send(response)
        except StopIteration as done:
            return done.value
        response = _resolve({0: requests})[0]


def endpoint_forces(flows):
    """Prepare all ports, resolve their pure requests, then publish their forces."""
    forces = [None] * len(flows)
    pending = []
    try:
        for index, flow in enumerate(flows):
            try:
                request = next(flow)
            except StopIteration as done:
                forces[index] = done.value
            else:
                pending.append((index, flow, request))
        if pending:
            response = yield [request for _, _, request in pending]
            for value in response:
                if isinstance(value, Exception):
                    raise value
            for (index, flow, _), value in zip(pending, response):
                try:
                    flow.send(value)
                except StopIteration as done:
                    forces[index] = done.value
                else:
                    raise RuntimeError("a bearing port requested force twice")
        return forces
    finally:
        for flow in flows:
            flow.close()
