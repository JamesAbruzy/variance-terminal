import type { ReactNode } from "react";
import { PageTitle } from "./PageTitle";
import { SectionLabel } from "./ui/SectionLabel";

interface PageHeadingProps {
  title: string;
  tip: string;
  description: ReactNode;
}

/**
 * Page title (small uppercase label + ⓘ) with a one-sentence description under it. Every
 * signed-in page renders one, so it also names the browser tab after the same visible title.
 */
export function PageHeading({ title, tip, description }: PageHeadingProps) {
  return (
    <div className="flex flex-col gap-0.5">
      <PageTitle title={title} />
      <SectionLabel as="h1" tip={tip}>
        {title}
      </SectionLabel>
      <p className="m-0 max-w-3xl text-[12px] text-muted">{description}</p>
    </div>
  );
}

/** Bordered "Coming in Phase N" panel for features that are not built yet. */
export function ComingInPhase({ phase, children }: { phase: number; children?: ReactNode }) {
  return (
    <div className="rounded border border-dashed border-border bg-panel px-3 py-6 text-center">
      <div className="num text-[12px] font-semibold tracking-[.06em] text-muted uppercase">
        Coming in Phase {phase}
      </div>
      {children ? <div className="mt-1 text-[12px] text-muted">{children}</div> : null}
    </div>
  );
}

interface PagePlaceholderProps extends PageHeadingProps {
  phase: number;
  details?: ReactNode;
}

/** A whole page that only announces which phase builds it, in the real visual language. */
export function PagePlaceholder({ title, tip, description, phase, details }: PagePlaceholderProps) {
  return (
    <section className="flex flex-col gap-2 rounded border border-border bg-bg p-2">
      <PageHeading title={title} tip={tip} description={description} />
      <ComingInPhase phase={phase}>{details}</ComingInPhase>
    </section>
  );
}
