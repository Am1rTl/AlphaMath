import React, { useEffect, useRef } from 'react';
import * as d3 from 'd3';
import { ProofNode, NodeStatus } from '../types';

interface TreeVisualizerProps {
  data: ProofNode;
  onNodeClick: (node: ProofNode) => void;
  selectedNodeId: string | null;
}

const TreeVisualizer: React.FC<TreeVisualizerProps> = ({ data, onNodeClick, selectedNodeId }) => {
  const svgRef = useRef<SVGSVGElement>(null);
  const wrapperRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!data || !svgRef.current || !wrapperRef.current) return;

    const width = wrapperRef.current.clientWidth;
    const height = wrapperRef.current.clientHeight;
    const isSolved = data.status === NodeStatus.VERIFIED;
    
    // Clear previous render
    d3.select(svgRef.current).selectAll("*").remove();

    const svg = d3.select(svgRef.current)
      .attr("width", width)
      .attr("height", height)
      .append("g");

    // Create hierarchy
    const root = d3.hierarchy<ProofNode>(data);
    
    // --- DYNAMIC SIZING ---
    const leafCount = root.leaves().length;
    const dynamicHeight = Math.max(300, leafCount * 60); 
    const layoutHeight = Math.min(height - 80, dynamicHeight);
    const layoutWidth = width - 120; 

    const treeLayout = d3.tree<ProofNode>()
      .size([layoutHeight, layoutWidth]); 
      
    treeLayout(root);

    const centerOffset = (height - layoutHeight) / 2;
    svg.attr("transform", `translate(${60}, ${centerOffset + 20})`);

    // --- LINKS ---
    svg.selectAll('path.link')
      .data(root.links())
      .enter()
      .append('path')
      .attr('class', 'link')
      .attr('d', d3.linkHorizontal<d3.HierarchyPointNode<ProofNode>, d3.HierarchyPointNode<ProofNode>>()
        .x(d => d.y)
        .y(d => d.x) as any
      )
      .attr('fill', 'none')
      .attr('stroke', d => {
        if (isSolved) {
            return d.target.data.status === NodeStatus.VERIFIED ? '#10b981' : '#334155';
        }
        // Highlight paths being searched currently
        if (d.target.data.status === NodeStatus.SEARCHING) return '#eab308';
        return '#475569';
      })
      .attr('stroke-width', d => {
         if (isSolved && d.target.data.status === NodeStatus.VERIFIED) return 3;
         if (d.target.data.status === NodeStatus.SEARCHING) return 2;
         return 1;
      })
      .attr('opacity', d => {
          if (isSolved && d.target.data.status !== NodeStatus.VERIFIED) return 0.1;
          return 1;
      })
      .attr('stroke-dasharray', d => {
          if (d.target.data.status === NodeStatus.SEARCHING && !isSolved) return "4,4";
          return "0";
      });

    // --- NODES ---
    const nodes = svg.selectAll('g.node')
      .data(root.descendants())
      .enter()
      .append('g')
      .attr('class', 'node')
      .attr('transform', d => `translate(${d.y},${d.x})`)
      .on('click', (event, d) => {
        onNodeClick(d.data);
      })
      .style('cursor', 'pointer');

    // Pulse animation for verified/searching
    nodes.each(function(d) {
        const g = d3.select(this);
        
        if (isSolved && d.data.status === NodeStatus.VERIFIED && !d.children) {
            // Win pulse
             g.append('circle')
             .attr('r', 20)
             .attr('fill', '#10b981')
             .attr('opacity', 0.4)
             .append('animate')
             .attr('attributeName', 'r')
             .attr('from', '10')
             .attr('to', '30')
             .attr('dur', '1.5s')
             .attr('repeatCount', 'indefinite')
             .select(function() { return this.parentNode; })
             .append('animate')
             .attr('attributeName', 'opacity')
             .attr('from', '0.4')
             .attr('to', '0')
             .attr('dur', '1.5s')
             .attr('repeatCount', 'indefinite');
        } else if (d.data.status === NodeStatus.SEARCHING) {
            // Searching Pulse
            g.append('circle')
             .attr('r', 15)
             .attr('fill', '#eab308')
             .attr('opacity', 0.3)
             .append('animate')
             .attr('attributeName', 'r')
             .attr('from', '5')
             .attr('to', '20')
             .attr('dur', '1s')
             .attr('repeatCount', 'indefinite');
        }
    });

    // Main Circle
    nodes.append('circle')
      .attr('r', d => d.data.id === selectedNodeId ? 10 : 6)
      .attr('fill', d => {
        if (d.data.id === selectedNodeId) return '#3b82f6';
        
        if (isSolved) {
             if (d.data.status === NodeStatus.VERIFIED) return '#10b981';
             return '#1e293b';
        }

        switch (d.data.status) {
          case NodeStatus.VERIFIED: return '#10b981';
          case NodeStatus.FAILED: return '#ef4444';
          case NodeStatus.SEARCHING: return '#eab308';
          case NodeStatus.PENDING: return '#1e293b'; // Darker for pending/unused
          default: return '#64748b';
        }
      })
      .attr('stroke', d => {
        if (d.data.id === selectedNodeId) return '#fff';
        return isSolved && d.data.status !== NodeStatus.VERIFIED ? '#334155' : '#fff';
      })
      .attr('stroke-width', 1.5)
      .attr('opacity', d => {
         if (isSolved && d.data.status !== NodeStatus.VERIFIED) return 0.3;
         // Fade out PENDING nodes (discarded by beam search)
         if (d.data.status === NodeStatus.PENDING && d.depth > 0) return 0.4;
         return 1;
      });

    // Labels
    nodes.append('text')
      .attr('dy', -15)
      .attr('dx', 0)
      .attr('text-anchor', 'middle')
      .text(d => {
          const name = d.data.name;
          if (d.depth === 0) return "Root"; 
          return name.length > 15 ? name.substring(0, 15) + '...' : name;
      })
      .style('fill', d => {
          if (isSolved && d.data.status === NodeStatus.VERIFIED) return '#10b981';
          return '#e2e8f0';
      }) 
      .style('font-weight', d => d.data.status === NodeStatus.VERIFIED ? 'bold' : 'normal')
      .style('font-size', '10px')
      .style('font-family', 'monospace')
      .style('text-shadow', '0 1px 2px rgba(0,0,0,0.9)')
      .style('opacity', d => {
         if (isSolved && d.data.status !== NodeStatus.VERIFIED) return 0.2;
         if (d.data.status === NodeStatus.PENDING && d.depth > 0) return 0.4;
         return 1;
      });

    // Probability Badge (Beam Search Score)
    nodes.filter(d => d.data.probability !== undefined && d.depth === 1)
      .append('rect')
      .attr('x', -12)
      .attr('y', 10)
      .attr('width', 24)
      .attr('height', 12)
      .attr('rx', 4)
      .attr('fill', '#0f172a')
      .attr('stroke', d => d.data.status === NodeStatus.PENDING ? '#334155' : '#3b82f6')
      .attr('opacity', d => isSolved && d.data.status !== NodeStatus.VERIFIED ? 0 : 1);

    nodes.filter(d => d.data.probability !== undefined && d.depth === 1)
      .append('text')
      .attr('dy', 19)
      .attr('text-anchor', 'middle')
      .text(d => d.data.probability ? (d.data.probability * 100).toFixed(0) + '%' : '')
      .style('fill', d => d.data.status === NodeStatus.PENDING ? '#64748b' : '#60a5fa')
      .style('font-size', '8px')
      .style('font-family', 'monospace')
      .style('opacity', d => isSolved && d.data.status !== NodeStatus.VERIFIED ? 0 : 1);

    const zoom = d3.zoom<SVGSVGElement, unknown>()
      .scaleExtent([0.5, 2])
      .on('zoom', (event) => {
        svg.attr('transform', event.transform);
      });

    d3.select(svgRef.current).call(zoom);

  }, [data, onNodeClick, selectedNodeId]);

  return (
    <div ref={wrapperRef} className="w-full h-full overflow-hidden bg-slate-950 rounded-lg border border-slate-800 shadow-inner relative">
      <div className="absolute top-2 left-2 z-10 bg-slate-900/80 px-2 py-1 rounded text-[10px] text-slate-500 pointer-events-none border border-slate-800">
        Parallel Beam Search • % = Confidence Score
      </div>
      <svg ref={svgRef} className="w-full h-full" />
    </div>
  );
};

export default TreeVisualizer;