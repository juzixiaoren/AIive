import "./WorkerPlan.css";

export function WorkerPlan({ steps }: { steps?: string[] }) {
  if (!steps?.length) return null;
  return (
    <details className="worker-plan">
      <summary>工作计划 <span>{steps.length} 步</span></summary>
      <ol>
        {steps.map((step, index) => <li key={index}>{step}</li>)}
      </ol>
    </details>
  );
}
