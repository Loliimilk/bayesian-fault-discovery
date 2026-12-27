"""Exact directed betweenness and the optional centrality coverage filter."""
from collections import deque
from fractions import Fraction


COVERAGE = Fraction(4, 5)
MINIMUM = 2


def betweenness(nodes, edges):
    """Brandes on a simple unweighted graph, excluding path endpoints."""
    nodes = tuple(nodes)
    if not nodes or any(not isinstance(v, str) or not v.strip() for v in nodes) or len(set(nodes)) != len(nodes):
        raise ValueError("Expected distinct nonempty target names")
    outgoing = {v: set() for v in nodes}
    for start, end in edges:
        if start not in outgoing or end not in outgoing or start == end:
            raise ValueError("Expected an edge between distinct registered targets")
        # A dependency shared by two routes is still one directed edge.
        outgoing[start].add(end)

    raw = dict.fromkeys(nodes, Fraction(0))
    for source in nodes:
        parents = {v: [] for v in nodes}
        distance = {source: 0}
        paths = dict.fromkeys(nodes, 0)
        paths[source] = 1
        queue = deque([source])
        order = []
        while queue:
            v = queue.popleft()
            order.append(v)
            for w in outgoing[v]:
                if w not in distance:
                    distance[w] = distance[v] + 1
                    queue.append(w)
                if distance[w] == distance[v] + 1:
                    parents[w].append(v)
                    paths[w] += paths[v]

        dependency = dict.fromkeys(nodes, Fraction(0))
        for w in reversed(order):
            for v in parents[w]:
                dependency[v] += Fraction(paths[v], paths[w]) * (1 + dependency[w])
            if w != source:
                raw[w] += dependency[w]

    scale = (len(nodes) - 1) * (len(nodes) - 2)
    return {v: value / scale if scale else Fraction(0) for v, value in raw.items()}


def review(nodes, edges):
    """Report a separate filter without changing the full coordinate order."""
    scores = betweenness(nodes, edges)
    # Stable sort presents ties in registry order. The cutoff includes the entire group.
    ranking = sorted(scores, key=scores.get, reverse=True)
    total = sum(scores.values())
    retained = Fraction(0)
    selected = []
    for v in ranking:
        if (len(selected) >= MINIMUM and retained >= COVERAGE * total
                and scores[v] < scores[selected[-1]]):
            break
        retained += scores[v]
        selected.append(v)

    scale = (len(scores) - 1) * (len(scores) - 2)
    return {
        "full_targets": list(scores),
        "normalizer": scale,
        "ranking": [{"target": v, "raw": str(scores[v] * scale), "normalized": str(scores[v])}
                    for v in ranking],
        "filter": {
            "threshold": str(COVERAGE),
            "minimum": MINIMUM,
            "include_boundary_ties": True,
            "selected": [v for v in scores if v in selected],
            "excluded": [v for v in scores if v not in selected],
            "retained_raw": str(retained * scale),
            "total_raw": str(total * scale),
            "coverage": str(retained / total) if total else None,
        },
    }
