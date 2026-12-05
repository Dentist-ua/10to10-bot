# -*- coding: utf-8 -*-
"""Рандомна вибірка завдань із балансом між категоріями."""

import random


def format_task(template, norma):
    """Безпечно підставляє норму {n} у шаблон завдання."""
    return template.replace("{n}", str(norma))


def _round_robin_pick(cats, queues, limit, chosen, seen_texts):
    """Добір завдань по колу з категорій без повторів тексту."""
    while len(chosen) < limit:
        made_progress = False
        for c in cats:
            if len(chosen) >= limit:
                break
            while queues[c]:
                item = queues[c].pop()
                if item not in seen_texts:
                    seen_texts.add(item)
                    chosen.append((c, item))
                    made_progress = True
                    break
        if not made_progress:
            break


def pick_tasks(pool, n, exclude_texts=None, disabled_categories=None, norma=None):
    """
    Повертає список кортежів (категорія, текст) — до n завдань.
    Бере по колу з різних категорій, щоб не було однотипних завдань підряд.
    Спочатку намагається уникати exclude_texts; якщо свіжих завдань менше n,
    добирає з решти пулу.
    """
    if n <= 0:
        return []

    disabled = set(disabled_categories or ())
    excluded = set(exclude_texts or ())

    cats = [c for c in pool.keys() if c not in disabled and pool[c]]
    if not cats:
        return []

    random.shuffle(cats)

    fresh_queues = {}
    fallback_queues = {}
    for c in cats:
        fresh, fallback = [], []
        for tmpl in pool[c]:
            rendered = format_task(tmpl, norma) if norma is not None else tmpl
            if tmpl in excluded or rendered in excluded:
                fallback.append(tmpl)
            else:
                fresh.append(tmpl)
        random.shuffle(fresh)
        random.shuffle(fallback)
        fresh_queues[c] = fresh
        fallback_queues[c] = fallback

    chosen = []
    seen_texts = set()
    _round_robin_pick(cats, fresh_queues, n, chosen, seen_texts)
    if len(chosen) < n:
        _round_robin_pick(cats, fallback_queues, n, chosen, seen_texts)
    return chosen
