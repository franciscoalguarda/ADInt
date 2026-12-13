from collections import Counter, defaultdict
from heapq import heapify, heapreplace


def distribute_answers(rows, professor_ids, reservations):
    pending = defaultdict(list)
    loads = Counter()
    professor_questions = dict(reservations)
    for answer, professor_id in rows:
        question = answer.question_number
        if professor_id is not None:
            loads[professor_id] += 1
            professor_questions[professor_id] = question
        elif not answer.evaluated:
            pending[question].append(answer)

    groups = defaultdict(list)
    available = []
    for professor_id in sorted(professor_ids):
        question = professor_questions.get(professor_id)
        if question is None:
            available.append(professor_id)
        else:
            groups[question].append(professor_id)

    # Give every question a dedicated group before adding professors to any group.
    questions = sorted(pending, key=lambda question: (-len(pending[question]), question))
    uncovered = [question for question in questions if not groups[question]]
    for question, professor_id in zip(uncovered, available):
        groups[question].append(professor_id)

    remaining = available[len(uncovered):]
    question_loads = {
        question: len(pending[question]) + sum(loads[professor_id] for professor_id in groups[question])
        for question in questions
    }
    new_members = Counter(uncovered[:len(available)])
    for professor_id in remaining:
        question = max(
            (number for number in questions if new_members[number] < len(pending[number])),
            key=lambda number: (question_loads[number] / len(groups[number]), -number),
            default=None,
        )
        if question is None:
            break
        groups[question].append(professor_id)
        new_members[question] += 1

    assigned_count = 0
    for question in questions:
        ranked_loads = [(loads[professor_id], professor_id) for professor_id in groups[question]]
        if not ranked_loads:
            continue
        heapify(ranked_loads)
        for answer in pending[question]:
            load, professor_id = ranked_loads[0]
            answer.professor_id = professor_id
            heapreplace(ranked_loads, (load + 1, professor_id))
            assigned_count += 1
    return assigned_count
