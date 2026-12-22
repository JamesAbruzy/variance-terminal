import { Link } from "react-router";
import { PageHeading } from "../components/PagePlaceholder";

export function NotFoundPage() {
  return (
    <section className="flex flex-col gap-2 rounded border border-border bg-bg p-2">
      <PageHeading
        title="Page not found"
        tip="The address in the URL bar does not match any page of the terminal."
        description="There is no page at this address."
      />
      <Link to="/grids" className="text-primary hover:underline">
        Go to Grid Trading
      </Link>
    </section>
  );
}
