// The warnings about exposing the service, on the Overview and in Settings: a file of its own, so the Overview, which
// opens first, does not take the Settings section's script with it.
import { TriangleAlert } from "lucide-react";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";

export function Warnings({ warnings }: { warnings: string[] }) {
  if (!warnings.length) return null;
  return (
    <Alert variant="warning" role="note">
      <TriangleAlert aria-hidden="true" />
      <AlertTitle>Check before exposing this service</AlertTitle>
      <AlertDescription>
        <ul className="grid list-disc gap-0.5 pl-4">
          {warnings.map((w) => (
            <li key={w}>{w}</li>
          ))}
        </ul>
      </AlertDescription>
    </Alert>
  );
}
