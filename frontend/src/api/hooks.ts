/** React Query hooks: caching, refetching and invalidation for server data. */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { deleteDocument, fetchMetrics, listDocuments } from "./client";

export const queryKeys = {
  documents: ["documents"] as const,
  metrics: (days: number) => ["metrics", days] as const,
};

export function useDocuments() {
  return useQuery({ queryKey: queryKeys.documents, queryFn: listDocuments });
}

export function useDeleteDocument() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: deleteDocument,
    onSettled: () => client.invalidateQueries({ queryKey: queryKeys.documents }),
  });
}

export function useMetrics(days: number) {
  return useQuery({ queryKey: queryKeys.metrics(days), queryFn: () => fetchMetrics(days) });
}
