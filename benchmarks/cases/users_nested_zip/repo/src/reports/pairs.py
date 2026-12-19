"""Pairs up column names and values for our CSV reports."""


def pair_columns(names: list[str], values: list[str]) -> dict:
    return dict(zip(names, values))
