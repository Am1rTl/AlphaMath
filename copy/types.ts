export enum NodeStatus {
  PENDING = 'PENDING',
  SEARCHING = 'SEARCHING',
  VERIFIED = 'VERIFIED',
  FAILED = 'FAILED',
  PARTIAL = 'PARTIAL'
}

export interface ProofNode {
  id: string;
  name: string; // Short description of step/tactic
  status: NodeStatus;
  children?: ProofNode[];
  details?: string; // Full formal code or reasoning
  probability?: number; // Simulated confidence score
}

export interface LogEntry {
  id: string;
  timestamp: string;
  message: string;
  type: 'info' | 'success' | 'error' | 'system';
}

export interface SolverState {
  problem: string;
  isSolving: boolean;
  currentPhase: 'idle' | 'parsing' | 'generating_candidates' | 'formalizing' | 'verifying';
}