import { Suspense } from "react";
import { PipelineRoute } from "./PipelineRoute";
export default function Page() {
  return (
    <Suspense fallback={<p role="status">불러오는 중…</p>}>
      <PipelineRoute />
    </Suspense>
  );
}
