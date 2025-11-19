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
  strategy: string
): Promise<ProofNode[]> => {
  const data = await jsonFetch<{ refinements: ProofNode[] }>("/refinements", {
    problem,
    strategy,
  });
  return data.refinements || [];
};

export const formalizeStrategy = async (
  problem: string,
  strategyDetail: string
): Promise<string> => {
  const data = await jsonFetch<{ code: string }>("/formalize", {
    problem,
    tactic: strategyDetail,
  });
  return data.code || "-- no code generated --";
};

export const verifyProofStep = async (
  formalCode: string
): Promise<{ valid: boolean; message: string }> => {
  const data = await jsonFetch<{ valid: boolean; message: string }>("/verify", {
    code: formalCode,
  });
  return {
    valid: data.valid,
    message: data.message || "",
  };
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
