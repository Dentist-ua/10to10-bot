# -*- coding: utf-8 -*-
"""Рандомна вибірка завдань із балансом між категоріями."""

import random


def pick_tasks(pool, n):
    """
    Повертає список кортежів (категорія, текст) — n завдань.
    Бере по колу з різних категорій, щоб не було 7 віджимань підряд.
    Без повторів. Якщо пул менший за n — поверне скільки є.
    """
    cats = list(pool.keys())
    random.shuffle(cats)
    # для кожної категорії — перемішана черга її завдань
    queues = {c: random.sample(pool[c], len(pool[c])) for c in cats}

    chosen = []
    while len(chosen) < n:
        made_progress = False
        for c in cats:
            if len(chosen) >= n:
                break
            if queues[c]:
                chosen.append((c, queues[c].pop()))
                made_progress = True
        if not made_progress:  # усі черги порожні
            break
    return chosen
