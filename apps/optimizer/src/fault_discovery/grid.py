"""Outcome-independent traversal of the full eleven-target delay grid."""
from .fault_space import DelayCommand, DelaySpace, LEVELS_MS, MAX_ACTIVE


TRAVERSAL = "round-robin-11-v1"
DOSES_MS = (400, 150, 800, 50, 1500)
BLOCK_SIZE = 26


def grid_order(space: DelaySpace) -> tuple[DelayCommand, ...]:
    """Interleave singles with disjoint pairs, using only canonical commands."""
    if (not isinstance(space, DelaySpace) or len(space.target_order) != 11
            or MAX_ACTIVE != 2 or tuple(sorted(DOSES_MS)) != LEVELS_MS[1:]):
        raise ValueError("This traversal requires eleven targets and five positive delay levels")

    pool = {command.delays_ms: command for command in space.commands()}
    order = []

    def take(*assignments):
        vector = [0] * 11
        for index, ms in assignments:
            vector[index] = ms
        command = pool.pop(tuple(vector), None)
        if command is None:
            raise ValueError("Duplicate or unknown grid command")
        order.append(command)

    # Each round leaves one target idle and pairs the ten others around it.
    # A given pair returns every 11 rounds, cycling through all 25 dose pairs.
    for block in range(55):
        for row in range(5):
            center = (5 * block + row) % 11
            for offset in range(1, 6):
                if row == 2 and offset == 3:
                    # Slot 13 of 26, on this round's idle target.
                    take((center, DOSES_MS[block % 5]))
                left = (offset - 1 + row + block) % 5
                right = (left + row + 1) % 5
                take(((center - offset) % 11, DOSES_MS[left]),
                     ((center + offset) % 11, DOSES_MS[right]))

    if pool:
        raise ValueError("Incomplete grid traversal")
    return tuple(order)
