import React from 'react';
import { FileCode, Check, AlertTriangle } from 'lucide-react';
import { ProofNode, NodeStatus } from '../types';

interface CodePanelProps {
  selectedNode: ProofNode | null;
}

const CodePanel: React.FC<CodePanelProps> = ({ selectedNode }) => {
  if (!selectedNode) {
    return (
      <div className="h-full flex flex-col items-center justify-center text-slate-500 bg-slate-900 rounded-lg border border-slate-700">
        <FileCode size={48} className="mb-4 opacity-20" />
        <p>Select a node to view details or code.</p>
      </div>
    );
  }

  return (
    <div className="h-full flex flex-col bg-slate-900 rounded-lg border border-slate-700 overflow-hidden">
      <div className="flex items-center justify-between px-4 py-2 bg-slate-800 border-b border-slate-700">
        <div className="flex items-center gap-2">
            <FileCode size={16} className="text-slate-400" />
            <span className="text-slate-200 font-medium truncate max-w-[200px]">{selectedNode.name}</span>
        </div>
        <div className="flex items-center gap-2">
            {selectedNode.status === NodeStatus.VERIFIED && <span className="flex items-center text-xs text-green-400"><Check size={12} className="mr-1"/> Verified</span>}
            {selectedNode.status === NodeStatus.FAILED && <span className="flex items-center text-xs text-red-400"><AlertTriangle size={12} className="mr-1"/> Failed</span>}
        </div>
      </div>
      
      <div className="flex-1 p-4 overflow-auto">
        <div className="mb-4">
            <h4 className="text-xs uppercase tracking-wider text-slate-500 mb-1">Description</h4>
            <p className="text-slate-300 text-sm leading-relaxed">
                {selectedNode.details || "No description available."}
            </p>
        </div>

        {selectedNode.status !== NodeStatus.PENDING && (
            <div className="mt-4">
                <h4 className="text-xs uppercase tracking-wider text-slate-500 mb-2">Formal Verification (Lean 4)</h4>
                <pre className="bg-black p-4 rounded border border-slate-800 text-xs font-mono text-green-300 overflow-x-auto">
                    <code>{selectedNode.details?.includes('theorem') ? selectedNode.details : "// Formal code generation pending or failed..."}</code>
                </pre>
            </div>
        )}
      </div>
    </div>
  );
};

export default CodePanel;