"""Lean4 gap desk: a PequalNP-shaped multi-agent formalization factory on Google ADK.

Pipeline: prose problem -> Lean statement (Formalizer) -> red-team gate ->
verified reductions (Cutter) -> Lean proofs (Builder) -> glue -> root theorem.
The desk (leases, scoring, cut registration, glue) is the state machine; the
agents are stateless workers that cannot bypass it.
"""
from .config import SETTINGS
from .desk import Desk
from .models import CutProposal, Kind, Level, Program, ProofSubmission, Status, Unit
from .runtime import Runtime

__all__ = [
    "SETTINGS", "Desk", "Runtime", "Program", "Unit", "Kind", "Level", "Status",
    "CutProposal", "ProofSubmission",
]
__version__ = "0.1.0"
