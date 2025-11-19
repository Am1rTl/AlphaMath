import { ProofNode } from "../types";

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || "http://localhost:5000/api";

const jsonFetch = async <T>(path: string, body: Record<string, unknown>): Promise<T> => {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
  });

  if (!response.ok) {
    const message = await response.text();
    throw new Error(message || `Request failed with status ${response.status}`);
  }

  return response.json() as Promise<T>;
};

export const generateStrategies = async (problem: string): Promise<ProofNode[]> => {
  const data = await jsonFetch<{ strategies: ProofNode[] }>("/strategies", { problem });
  return data.strategies || [];
};

export const generateRefinements = async (
  problem: string,
  strategy: string,
  context = ""
): Promise<ProofNode[]> => {
  const data = await jsonFetch<{ refinements: ProofNode[] }>("/refinements", {
    problem,
    strategy,
    context,
  });
  return data.refinements || [];
};

export const formalizeStrategy = async (
  problem: string,
  strategyDetail: string,
  context = ""
): Promise<string> => {
  const data = await jsonFetch<{ code: string }>("/formalize", {
    problem,
    tactic: strategyDetail,
    context,
  });
  return data.code || "-- no code generated --";
};

export const verifyProofStep = async (
  problem: string,
  tactic: string,
  formalCode: string
): Promise<{ valid: boolean; message: string; finalAnswer: string; goalState: string }> => {
  const data = await jsonFetch<{
    valid: boolean;
    message: string;
    finalAnswer: string;
    goalState: string;
  }>("/verify", {
    code: formalCode,
    problem,
    tactic,
  });
  return {
    valid: data.valid,
    message: data.message || "",
    finalAnswer: data.finalAnswer || "",
    goalState: data.goalState || "",
  };
};

export const repairFormalization = async (
  problem: string,
  tactic: string,
  code: string,
  error: string,
  context = "",
  goalState = ""
): Promise<string> => {
  const data = await jsonFetch<{ code: string }>("/repair", {
    problem,
    tactic,
    code,
    error,
    context,
    goalState,
  });
  return data.code || "";
};

export const ensureApiConfigured = async (): Promise<boolean> => {
  try {
    const response = await fetch(`${API_BASE_URL}/health`);
    if (!response.ok) return false;
    const payload = await response.json();
    return Boolean(payload?.openrouter);
  } catch {
    return false;
  }
};
