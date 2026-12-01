import { api, API_URL } from "@/lib/api-client";
import { tokenStore } from "@/lib/token-store";
import type { Page, Query, QueryRequest } from "@/types/api";

export async function submitQuery(payload: QueryRequest): Promise<Query> {
  const { data } = await api.post<Query>("/query", payload);
  return data;
}

export async function submitQueryStream(
  payload: QueryRequest,
  onToken: (token: string) => void,
): Promise<Query> {
  const token = tokenStore.getAccess();
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }

  const response = await fetch(`${API_URL}/query/stream`, {
    method: "POST",
    headers,
    body: JSON.stringify(payload),
  });

  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(
      errorData.detail || errorData.message || `Query failed (${response.status})`,
    );
  }

  const reader = response.body?.getReader();
  if (!reader) {
    return submitQuery(payload);
  }

  const decoder = new TextDecoder();
  let buffer = "";
  let finalResult: Query | null = null;

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split("\n");
    buffer = lines.pop() ?? "";
    for (const line of lines) {
      const trimmed = line.trim();
      if (!trimmed || !trimmed.startsWith("data: ")) continue;
      try {
        const data = JSON.parse(trimmed.slice(6));
        if (data.token) {
          onToken(data.token);
        } else if (data.result) {
          finalResult = data.result as Query;
        } else if (data.error) {
          throw new Error(data.error);
        }
      } catch (err) {
        if (err instanceof Error && !err.message.includes("JSON")) {
          throw err;
        }
      }
    }
  }

  if (!finalResult) {
    throw new Error("No response received from streaming query");
  }
  return finalResult;
}

export interface ListQueriesParams {
  limit?: number;
  offset?: number;
}

export async function listQueries(
  params: ListQueriesParams = {},
): Promise<Page<Query>> {
  const { data } = await api.get<Page<Query>>("/query", { params });
  return data;
}

export async function getQuery(queryId: string): Promise<Query> {
  const { data } = await api.get<Query>(`/query/${queryId}`);
  return data;
}
