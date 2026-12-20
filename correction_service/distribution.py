from collections import Counter, defaultdict
from heapq import heapify, heapreplace


def rebalance_question(rows, professor_ids):
    """Balance total workload, keeping evaluated answers and minimizing transfers."""
    loads = Counter(owner for answer, owner in rows if answer.evaluated)
    pending = [(answer, owner) for answer, owner in rows if not answer.evaluated]
    targets = Counter()
    ranked_loads = [(loads[professor_id], professor_id) for professor_id in sorted(professor_ids)]
    heapify(ranked_loads)
    for _ in pending:
        load, professor_id = ranked_loads[0]
        targets[professor_id] += 1
        heapreplace(ranked_loads, (load + 1, professor_id))

    remaining = []
    for answer, owner in pending:
        if targets[owner] > 0:
            answer.professor_id = owner
            targets[owner] -= 1
        else:
            remaining.append(answer)
    for professor_id in sorted(professor_ids):
        for _ in range(targets[professor_id]):
            remaining.pop().professor_id = professor_id
    return sum(answer.professor_id != owner for answer, owner in pending)


def distribute_answers(rows, professor_ids, reservations):
    question_rows = defaultdict(list)
    pending = Counter()
    loads = Counter()
    professor_questions = dict(reservations)
    for answer, professor_id in rows:
        question = answer.question_number
        question_rows[question].append((answer, professor_id))
        if professor_id is not None:
            professor_questions[professor_id] = question
            if answer.evaluated:
                loads[professor_id] += 1
        if not answer.evaluated:
            pending[question] += 1

    groups = defaultdict(list)
    available = []
    for professor_id in sorted(professor_ids):
        question = professor_questions.get(professor_id)
        if question is None:
            available.append(professor_id)
        else:
            groups[question].append(professor_id)

    # Give every question a dedicated group before adding professors to any group.
    questions = sorted(pending, key=lambda question: (-pending[question], question))
    uncovered = [question for question in questions if not groups[question]]
    for question, professor_id in zip(uncovered, available):
        groups[question].append(professor_id)

    remaining = available[len(uncovered):]
    question_loads = {
        question: pending[question] + sum(loads[professor_id] for professor_id in groups[question])
        for question in questions
    }
    members_without_corrections = Counter({
        question: sum(loads[professor_id] == 0 for professor_id in groups[question])
        for question in questions
    })
    for professor_id in remaining:
        question = max(
            (number for number in questions if members_without_corrections[number] < pending[number]),
            key=lambda number: (question_loads[number] / len(groups[number]), -number),
            default=None,
        )
        if question is None:
            break
        groups[question].append(professor_id)
        members_without_corrections[question] += 1

    assigned_count = 0
    for question in questions:
        if groups[question]:
            assigned_count += rebalance_question(question_rows[question], groups[question])
    return assigned_count
