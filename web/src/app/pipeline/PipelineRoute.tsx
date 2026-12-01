"use client";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback } from "react";
import {
  viewFromParams,
  viewHref,
  type PipelineView,
} from "../../lib/pipeline";
import { PipelineWorkspace } from "./PipelineWorkspace";
/** The static /pipeline page; ?source=, ?thread= and ?prompt= open details. */
export function PipelineRoute() {
  const params = useSearchParams();
  const router = useRouter();
  const navigate = useCallback(
    (view: PipelineView) => router.push(viewHref(view)),
    [router],
  );
  return (
    <PipelineWorkspace view={viewFromParams(params)} navigate={navigate} />
  );
}
