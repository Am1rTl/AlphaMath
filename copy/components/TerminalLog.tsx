import React, { useEffect, useRef } from 'react';
import { LogEntry } from '../types';
import { Terminal, Info, CheckCircle, XCircle, Cpu } from 'lucide-react';

interface TerminalLogProps {
  logs: LogEntry[];
}

const TerminalLog: React.FC<TerminalLogProps> = ({ logs }) => {
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    // 'nearest' prevents the whole page from jumping when a log is added
    bottomRef.current?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }, [logs]);

  const getIcon = (type: LogEntry['type']) => {
    switch (type) {
      case 'info': return <Info size={14} className="text-blue-400" />;
      case 'success': return <CheckCircle size={14} className="text-green-400" />;
      case 'error': return <XCircle size={14} className="text-red-400" />;
      case 'system': return <Cpu size={14} className="text-purple-400" />;
    }
  };

  return (
    <div className="flex flex-col h-full bg-black border border-slate-700 rounded-lg overflow-hidden font-mono text-sm shadow-md">
      <div className="flex items-center px-4 py-2 bg-slate-800 border-b border-slate-700 flex-none">
        <Terminal size={16} className="mr-2 text-slate-400" />
        <span className="text-slate-300 font-bold">System Log</span>
      </div>
      <div className="flex-1 overflow-y-auto p-4 space-y-2 min-h-0">
        {logs.length === 0 && (
          <div className="text-slate-600 italic">System ready. Waiting for input...</div>
        )}
        {logs.map((log) => (
          <div key={log.id} className="flex items-start gap-3 animate-fade-in">
            <span className="text-slate-500 text-xs min-w-[60px] mt-0.5">{log.timestamp}</span>
            <div className="mt-0.5 flex-none">{getIcon(log.type)}</div>
            <span className={`break-words ${log.type === 'error' ? 'text-red-300' : 'text-slate-300'}`}>
              {log.message}
            </span>
          </div>
        ))}
        <div ref={bottomRef} />
      </div>
    </div>
  );
};

export default TerminalLog;