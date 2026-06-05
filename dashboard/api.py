"""
FastAPI backend for the 13F Positioning Dashboard.

Wraps the existing PositioningAgent in a lightweight REST API.
Run:  uvicorn api:app --reload --port 8000
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from agent import PositioningAgent

app = FastAPI(title="13F Positioning Agent API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)

agent = PositioningAgent()


class QueryRequest(BaseModel):
    query: str
    force_deterministic: bool = False


class FeedbackRequest(BaseModel):
    query_id: int
    vote: int  # +1 upvote, -1 downvote
    save: bool = False


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "llm_enabled": agent.llm_enabled,
        "llm_provider": agent.llm_provider,
    }


@app.post("/api/query")
def run_query(req: QueryRequest):
    result = agent.query(req.query, force_deterministic=req.force_deterministic)
    query_id = agent.log_query(req.query, result)
    return {"query_id": query_id, **result}


@app.post("/api/feedback")
def submit_feedback(req: FeedbackRequest):
    agent.log_feedback(req.query_id, req.vote, req.save)
    return {"status": "ok"}


@app.get("/api/stats")
def stats():
    """Calibration / observability snapshot from the query log."""
    return agent.stats()


@app.get("/api/explain")
def explain(ticker: str):
    """Compliance trace: how many raw 13F lines each filter removes for a ticker."""
    return agent.compliance_trace(ticker)


@app.get("/api/consensus")
def consensus(top_n: int = 10):
    """Cross-filer consensus: names held by the most managers this quarter."""
    return agent.consensus(top_n)


@app.get("/api/examples")
def examples():
    return {
        "examples": [
            "Who are the top holders of AAPL?",
            "What is Berkshire Hathaway's largest position?",
            "How many shares of NVDA does Citadel hold?",
            "What did Scion buy or sell recently?",
            "Show me AAPL ownership trajectory",
            "Is NVDA crowded or dispersed?",
            "What % of AAPL float is held by these filers?",
            "Which funds added to Apple quarter-over-quarter?",
        ]
    }
