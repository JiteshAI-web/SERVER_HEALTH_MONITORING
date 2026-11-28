"""Shared command-line argument validation."""
import argparse


def positive_integer(value):
    result = int(value)
    if result <= 0:
        raise argparse.ArgumentTypeError("samples must be a positive integer")
    return result


