import React, { useState, useCallback, useRef } from 'react';
import { Brain, Play, RotateCw, Share2, CheckCircle2, Zap } from 'lucide-react';
import TreeVisualizer from './components/TreeVisualizer';
import TerminalLog from './components/TerminalLog';
import CodePanel from './components/CodePanel';
import { ProofNode, NodeStatus, LogEntry, SolverState } from './types';
import { generateStrategies, generateRefinements, formalizeStrategy, verifyProofStep } from './services/geminiService';

const BEAM_WIDTH = 3;

const INITIAL_ROOT: ProofNode = {
  id: 'root',
  name: 'Problem Statement',
  status: NodeStatus.PENDING,
  details: 'Waiting for problem input...',
  children: []
};

const INITIAL_PROBLEM = "Prove that for all integers n, if n^2 is even, then n is even.";

const App: React.FC = () => {
  const [problem, setProblem] = useState(INITIAL_PROBLEM);
  const [treeData, setTreeData] = useState<ProofNode>(INITIAL_ROOT);
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [solverState, setSolverState] = useState<SolverState>({
    problem: '',
    isSolving: false,
    currentPhase: 'idle'
  });
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>('root');
  
  // Ref to track if we found a solution across parallel threads
  const solutionFoundRef = useRef(false);

  const addLog = (message: string, type: LogEntry['type'] = 'info') => {
    const newLog: LogEntry = {
      id: Date.now().toString() + Math.random(),
      timestamp: new Date().toLocaleTimeString(),
      message,
      type
    };
    setLogs(prev => [...prev, newLog]);
  };

  // Helper to deeply update a node in the tree
  const updateNodeInTree = (root: ProofNode, targetId: string, updateFn: (node: ProofNode) => ProofNode): ProofNode => {
    if (root.id === targetId) {
      return updateFn(root);
    }
    if (root.children) {
      return {
        ...root,
        children: root.children.map(child => updateNodeInTree(child, targetId, updateFn))
      };
    }
    return root;
  };

  // Helper to append children to a specific node
  const addChildrenToNode = (root: ProofNode, parentId: string, newChildren: ProofNode[]): ProofNode => {
      return updateNodeInTree(root, parentId, (node) => ({
          ...node,
          children: [...(node.children || []), ...newChildren]
      }));
  };

  const handleStartSolver = async () => {
    if (!process.env.API_KEY) {
        alert("Please provide an API_KEY in the environment variables to run the simulation.");
        return;
    }

    // Reset State
    solutionFoundRef.current = false;
    setSolverState({ ...solverState, isSolving: true, currentPhase: 'parsing' });
    setTreeData({
      id: 'root',
      name: 'Problem Statement',
      status: NodeStatus.SEARCHING,
      details: problem,
      children: []
    });
    setLogs([]); 
    addLog(`Initializing OpenProof Solver (Beam Width: ${BEAM_WIDTH})...`, 'system');
    addLog(`Problem: ${problem}`, 'info');

    // --- Phase 1: Strategy Generation (Root -> Strategies) ---
    setSolverState(prev => ({ ...prev, currentPhase: 'generating_candidates' }));
    addLog('Phase 1: Generating strategies (Policy Network)...', 'system');
    
    const strategies = await generateStrategies(problem);
    
    if (strategies.length === 0) {
      addLog('Failed to generate strategies.', 'error');
      setSolverState(prev => ({ ...prev, isSolving: false, currentPhase: 'idle' }));
      setTreeData(prev => ({ ...prev, status: NodeStatus.FAILED }));
      return;
    }

    // Sort by probability for Beam Search
    const sortedStrategies = [...strategies].sort((a, b) => (b.probability || 0) - (a.probability || 0));
    const topStrategies = sortedStrategies.slice(0, BEAM_WIDTH);
    const discardedStrategies = sortedStrategies.slice(BEAM_WIDTH);

    // Mark discarded as partial/skipped
    discardedStrategies.forEach(s => s.status = NodeStatus.PENDING); 

    addLog(`Generated ${strategies.length} strategies. Expanding top ${topStrategies.length}...`, 'success');
    
    // Add all strategies to tree
    setTreeData(prev => ({
      ...prev,
      status: NodeStatus.PARTIAL,
      children: [...topStrategies, ...discardedStrategies]
    }));

    // --- Phase 2: Parallel Expansion (Beam Search) ---
    setSolverState(prev => ({ ...prev, currentPhase: 'generating_candidates' }));
    addLog('Phase 2: Parallel Refinement of Top Strategies...', 'system');

    // Launch parallel refinement for top strategies
    const expansionPromises = topStrategies.map(async (strategy) => {
        if (solutionFoundRef.current) return null;

        addLog(`[Parallel] Refining strategy: ${strategy.name} (${(strategy.probability! * 100).toFixed(0)}%)`, 'info');
        setTreeData(prev => updateNodeInTree(prev, strategy.id, n => ({ ...n, status: NodeStatus.SEARCHING })));

        const refinements = await generateRefinements(problem, strategy.details || "");
        
        if (refinements.length > 0) {
            setTreeData(prev => addChildrenToNode(prev, strategy.id, refinements));
        }
        
        return { strategy, refinements };
    });

    const expansionResults = await Promise.all(expansionPromises);
    const validExpansions = expansionResults.filter(r => r !== null) as { strategy: ProofNode, refinements: ProofNode[] }[];

    // --- Phase 3: Parallel Verification ---
    setSolverState(prev => ({ ...prev, currentPhase: 'verifying' }));
    addLog(`Phase 3: Parallel Verification of ${validExpansions.reduce((acc, curr) => acc + curr.refinements.length, 0)} tactics...`, 'system');

    // Flatten all refinements to a single array of tasks
    const verificationTasks = validExpansions.flatMap(({ strategy, refinements }) => 
        refinements.map(refinement => ({ strategy, refinement }))
    );

    // Execute verification in parallel
    await Promise.all(verificationTasks.map(async ({ strategy, refinement }) => {
        if (solutionFoundRef.current) return; // Stop work if solved

        addLog(`[Parallel] Formalizing: ${refinement.name}`, 'info');
        setTreeData(prev => updateNodeInTree(prev, refinement.id, n => ({ ...n, status: NodeStatus.SEARCHING })));

        const formalCode = await formalizeStrategy(problem, refinement.details || "");
        
        setTreeData(prev => updateNodeInTree(prev, refinement.id, n => ({ 
            ...n, 
            details: (n.details || "") + "\n\n" + formalCode 
        })));

        const verification = await verifyProofStep(formalCode);

        if (verification.valid) {
            addLog(`[SUCCESS] Tactic VERIFIED: ${refinement.name}`, 'success');
            
            // Update nodes
            setTreeData(prev => {
                let newState = updateNodeInTree(prev, refinement.id, n => ({ ...n, status: NodeStatus.VERIFIED }));
                newState = updateNodeInTree(newState, strategy.id, n => ({ ...n, status: NodeStatus.VERIFIED }));
                return { ...newState, status: NodeStatus.VERIFIED };
            });
            
            setSelectedNodeId(refinement.id);
            solutionFoundRef.current = true;
        } else {
            addLog(`[Fail] Verification failed: ${refinement.name}`, 'error');
            setTreeData(prev => updateNodeInTree(prev, refinement.id, n => ({ ...n, status: NodeStatus.FAILED })));
        }
    }));

    // Final Cleanup
    if (solutionFoundRef.current) {
        addLog("Proof successfully constructed!", 'success');
        // Mark non-verified top strategies as failed if they didn't win
        topStrategies.forEach(strat => {
             setTreeData(prev => {
                 // If not verified, mark as failed
                 const node = findNode(prev, strat.id);
                 if (node && node.status !== NodeStatus.VERIFIED) {
                     return updateNodeInTree(prev, strat.id, n => ({ ...n, status: NodeStatus.FAILED }));
                 }
                 return prev;
             });
        });
    } else {
        addLog("Beam search exhausted. No full proof found.", 'error');
        // Mark root as failed
        setTreeData(prev => ({ ...prev, status: NodeStatus.FAILED }));
    }
    
    setSolverState(prev => ({ ...prev, isSolving: false, currentPhase: 'idle' }));
  };

  const handleNodeClick = useCallback((node: ProofNode) => {
    setSelectedNodeId(node.id);
  }, []);

  const findNode = (root: ProofNode, id: string | null): ProofNode | null => {
    if (!id) return null;
    if (root.id === id) return root;
    if (root.children) {
      for (const child of root.children) {
        const found = findNode(child, id);
        if (found) return found;
      }
    }
    return null;
  };

  const selectedNode = findNode(treeData, selectedNodeId);

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100 font-sans selection:bg-blue-500/30 flex flex-col">
      {/* Header */}
      <header className="h-16 border-b border-slate-800 bg-slate-900/50 backdrop-blur flex items-center px-6 justify-between sticky top-0 z-20 flex-none">
        <div className="flex items-center gap-3">
          <div className="bg-blue-600 p-2 rounded-lg shadow-lg shadow-blue-900/20">
            <Brain size={24} className="text-white" />
          </div>
          <div>
            <h1 className="text-xl font-bold tracking-tight bg-clip-text text-transparent bg-gradient-to-r from-blue-400 to-emerald-400">
              OpenProof
            </h1>
            <p className="text-xs text-slate-400 font-mono">Automated Formal Verification System</p>
          </div>
        </div>
        <div className="flex items-center gap-4">
            <div className="hidden md:flex items-center gap-2 text-xs text-slate-500 font-mono bg-slate-900 px-3 py-1 rounded border border-slate-800">
                <div className={`w-2 h-2 rounded-full ${solverState.isSolving ? 'bg-green-500 animate-pulse' : 'bg-slate-600'}`}></div>
                STATUS: {solverState.isSolving ? solverState.currentPhase.toUpperCase() : 'READY'}
            </div>
            <div className="hidden md:flex items-center gap-1 text-xs text-slate-600 font-mono border border-slate-800 px-2 py-1 rounded">
                <Zap size={10} className="text-yellow-500" />
                BEAM_WIDTH: {BEAM_WIDTH}
            </div>
            <button className="p-2 hover:bg-slate-800 rounded-full transition-colors text-slate-400 hover:text-white">
                <Share2 size={20} />
            </button>
        </div>
      </header>

      {/* Main Content */}
      <main className="p-4 md:p-6 flex-1 flex flex-col gap-4 w-full max-w-[1600px] mx-auto">
        
        {/* Input Section */}
        <section className="flex flex-col md:flex-row gap-4 min-h-[80px] flex-none">
          <div className="flex-1 relative group">
            <textarea
              value={problem}
              onChange={(e) => setProblem(e.target.value)}
              disabled={solverState.isSolving}
              className="w-full h-full min-h-[80px] bg-slate-900 border border-slate-700 rounded-lg p-4 text-sm focus:ring-2 focus:ring-blue-500 focus:border-transparent outline-none resize-none transition-all font-mono text-slate-300 group-hover:border-slate-600 disabled:opacity-50"
              placeholder="Enter a mathematical proposition to prove..."
            />
            <div className="absolute bottom-3 right-3 text-xs text-slate-500 bg-slate-900 pl-2">
                LaTeX Supported
            </div>
          </div>
          <button
            onClick={handleStartSolver}
            disabled={solverState.isSolving || !problem.trim()}
            className={`px-8 py-3 md:py-0 rounded-lg font-bold text-sm flex flex-col items-center justify-center gap-1 transition-all shadow-lg
              ${solverState.isSolving 
                ? 'bg-slate-800 text-slate-500 cursor-not-allowed border border-slate-700' 
                : 'bg-gradient-to-br from-blue-600 to-blue-700 hover:from-blue-500 hover:to-blue-600 text-white shadow-blue-900/20 border border-blue-500/50'
              } md:w-32`}
          >
            {solverState.isSolving ? (
              <>
                <RotateCw size={20} className="animate-spin" />
                <span>Solving...</span>
              </>
            ) : (
              <>
                <Play size={20} className="ml-1" />
                <span>PROVE</span>
              </>
            )}
          </button>
        </section>

        {/* Dashboard Grid */}
        <section className="flex-1 grid grid-cols-1 lg:grid-cols-12 gap-4 min-h-[600px]">
          
          {/* Left: Tree Visualization */}
          <div className="lg:col-span-5 h-[400px] lg:h-auto flex flex-col gap-2">
            <div className="flex items-center justify-between text-xs font-bold text-slate-500 uppercase tracking-wider px-1">
              <span>Parallel Beam Search (K={BEAM_WIDTH})</span>
              {treeData.status === NodeStatus.VERIFIED && <span className="text-green-400 flex items-center gap-1"><CheckCircle2 size={12}/> Solved</span>}
            </div>
            <TreeVisualizer 
              data={treeData} 
              onNodeClick={handleNodeClick} 
              selectedNodeId={selectedNodeId}
            />
          </div>

          {/* Center: Code/Details Panel */}
          <div className="lg:col-span-4 h-[300px] lg:h-auto flex flex-col gap-2">
            <div className="text-xs font-bold text-slate-500 uppercase tracking-wider px-1">
              Node Inspector
            </div>
            <CodePanel selectedNode={selectedNode} />
          </div>

          {/* Right: Terminal Log */}
          <div className="lg:col-span-3 h-[200px] lg:h-auto flex flex-col gap-2">
             <div className="text-xs font-bold text-slate-500 uppercase tracking-wider px-1">
              Solver Logs
            </div>
            <TerminalLog logs={logs} />
          </div>

        </section>
      </main>
    </div>
  );
};

export default App;