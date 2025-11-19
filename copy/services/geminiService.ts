import { GoogleGenAI, Type, Schema } from "@google/genai";
import { ProofNode, NodeStatus } from "../types";

// Helper to get API Key
const getApiKey = (): string => {
  const key = process.env.API_KEY;
  if (!key) {
    console.error("API_KEY is missing in environment variables.");
    return "";
  }
  return key;
};

/**
 * Step 1: Analyze the problem and generate initial high-level strategies.
 * Mimics the "Policy Network" proposing actions.
 */
export const generateStrategies = async (problem: string): Promise<ProofNode[]> => {
  const apiKey = getApiKey();
  if (!apiKey) return [];

  const ai = new GoogleGenAI({ apiKey });

  const prompt = `
    You are an expert mathematician and automated theorem prover. 
    Analyze the following mathematical problem: "${problem}".
    
    Propose 3 to 5 distinct, high-level proof strategies (like "Proof by Induction", "Proof by Contradiction", "Direct Proof", "Case Analysis", etc.).
    Do not solve it yet, just name the approach and briefly describe it.
    
    CRITICAL: Estimate the probability (0.0 to 1.0) that this specific strategy will lead to a successful formal proof in Lean 4 for this problem.
    Return the result as a JSON array.
  `;

  const schema: Schema = {
    type: Type.ARRAY,
    items: {
      type: Type.OBJECT,
      properties: {
        strategyName: { type: Type.STRING, description: "Short name of the strategy" },
        description: { type: Type.STRING, description: "Brief explanation of the approach" },
        estimatedSuccess: { type: Type.NUMBER, description: "Probability between 0.0 and 1.0" }
      },
      required: ["strategyName", "description", "estimatedSuccess"]
    }
  };

  try {
    const response = await ai.models.generateContent({
      model: "gemini-2.5-flash",
      contents: [{ parts: [{ text: prompt }] }],
      config: {
        responseMimeType: "application/json",
        responseSchema: schema,
        thinkingConfig: { thinkingBudget: 1024 } 
      }
    });

    if (!response.text) return [];

    const strategies = JSON.parse(response.text);
    
    return strategies.map((s: any, index: number) => ({
      id: `strategy-${index}-${Date.now()}`,
      name: s.strategyName,
      details: s.description,
      status: NodeStatus.PENDING,
      probability: s.estimatedSuccess,
      children: []
    }));

  } catch (error) {
    console.error("Gemini Strategy Generation Error:", error);
    return [];
  }
};

/**
 * Step 1.5: Expand a strategy into specific tactics/steps.
 * This creates the "branches" of the tree.
 */
export const generateRefinements = async (problem: string, strategy: string): Promise<ProofNode[]> => {
  const apiKey = getApiKey();
  if (!apiKey) return [];

  const ai = new GoogleGenAI({ apiKey });

  const prompt = `
    Problem: "${problem}"
    Selected Strategy: "${strategy}"
    
    Break this strategy down into 2 specific tactical steps or sub-goals required to execute this proof in Lean 4.
    For example, if the strategy is Induction, steps might be "Prove Base Case" and "Prove Inductive Step".
  `;

  const schema: Schema = {
    type: Type.ARRAY,
    items: {
      type: Type.OBJECT,
      properties: {
        stepName: { type: Type.STRING, description: "Short name of the step" },
        details: { type: Type.STRING, description: "Technical detail of what needs to be proved" }
      },
      required: ["stepName", "details"]
    }
  };

  try {
    const response = await ai.models.generateContent({
      model: "gemini-2.5-flash",
      contents: [{ parts: [{ text: prompt }] }],
      config: {
        responseMimeType: "application/json",
        responseSchema: schema
      }
    });

    if (!response.text) return [];
    const steps = JSON.parse(response.text);

    return steps.map((s: any, index: number) => ({
        id: `tactic-${index}-${Date.now()}-${Math.random()}`,
        name: s.stepName,
        details: s.details,
        status: NodeStatus.PENDING,
        children: []
    }));
  } catch (e) {
    console.error("Refinement Error", e);
    return [];
  }
};

/**
 * Step 2: Formalize a strategy into Lean 4 code.
 */
export const formalizeStrategy = async (problem: string, strategyDetail: string): Promise<string> => {
  const apiKey = getApiKey();
  if (!apiKey) return "-- API Key Missing --";

  const ai = new GoogleGenAI({ apiKey });

  const prompt = `
    Problem: ${problem}
    Tactic/Step: ${strategyDetail}
    
    Translate this specific step into formal Lean 4 code. 
    Write a valid Lean 4 theorem statement (or 'example') and the proof block.
  `;

  const schema: Schema = {
    type: Type.OBJECT,
    properties: {
      code: { type: Type.STRING, description: "The valid Lean 4 code block" },
      comment: { type: Type.STRING, description: "A comment explaining the code" }
    },
    required: ["code"]
  };

  try {
    const response = await ai.models.generateContent({
      model: "gemini-2.5-flash",
      contents: [{ parts: [{ text: prompt }] }],
      config: {
        responseMimeType: "application/json",
        responseSchema: schema,
        temperature: 0.2
      }
    });

    if (!response.text) return "-- No code generated --";
    const result = JSON.parse(response.text);
    return result.code || "-- No code generated --";

  } catch (error) {
    console.error("Gemini Formalization Error:", error);
    return "-- Error generating formal code --";
  }
};

/**
 * Step 3: Verify the proof (Simulated).
 */
export const verifyProofStep = async (formalCode: string): Promise<{ valid: boolean; message: string }> => {
  const apiKey = getApiKey();
  if (!apiKey) return { valid: false, message: "API Key missing" };

  const ai = new GoogleGenAI({ apiKey });

  const prompt = `
    Review the following Lean 4 code snippet for syntax correctness and logical consistency.
    
    Code:
    ${formalCode}
    
    Is this likely to compile and be a valid step towards the proof?
    Return JSON: { "valid": boolean, "message": string }
  `;

   const schema: Schema = {
    type: Type.OBJECT,
    properties: {
      valid: { type: Type.BOOLEAN },
      message: { type: Type.STRING }
    },
    required: ["valid", "message"]
  };

  try {
    const response = await ai.models.generateContent({
      model: "gemini-2.5-flash",
      contents: [{ parts: [{ text: prompt }] }],
      config: {
        responseMimeType: "application/json",
        responseSchema: schema
      }
    });

    if (!response.text) return { valid: false, message: "Unknown error" };
    return JSON.parse(response.text);
  } catch (error) {
    return { valid: false, message: "Verification service failed" };
  }
};