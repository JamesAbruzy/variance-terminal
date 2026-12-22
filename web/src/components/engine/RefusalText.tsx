import { ApiError } from "../../api/client";

/**
 * An engine refusal as the operator reads it: the envelope's message, then each of its reasons
 * (and the grid maths' issues, when a grid cannot start) as a list. role="alert", so a refused
 * arm, switch or reset is announced, not just painted red.
 */
export function RefusalText({ error, className = "" }: { error: unknown; className?: string }) {
  if (error === null || error === undefined) return null;
  const message = error instanceof Error ? error.message : String(error);
  const reasons = error instanceof ApiError ? (error.reasons ?? []) : [];
  const issues = error instanceof ApiError ? (error.issues ?? []) : [];
  // The message often repeats the only reason; listing it twice reads like two problems.
  const extra = [...reasons, ...issues.map((i) => i.message)].filter((r) => r !== message);
  return (
    <div role="alert" className={`text-[12px] text-danger ${className}`}>
      <p className="m-0">{message}</p>
      {extra.length > 0 ? (
        <ul className="m-0 list-disc pl-5">
          {extra.map((reason) => (
            <li key={reason}>{reason}</li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
