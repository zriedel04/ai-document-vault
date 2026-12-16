import { Alert, Button, Group, Loader, Stack, Table, Text, Title } from "@mantine/core";
import { useState } from "react";

import { ERROR_TEXT } from "../api/documents";
import { useSessionState } from "../api/session-context";
import {
  ERROR_KIND_LABEL,
  PROVIDER_LABEL,
  TASK_LABEL,
  USAGE_ERROR_TEXT,
  type UsageCall,
  type UsageError,
  type UsageTotals,
  callCost,
  currentMonth,
  formatCount,
  formatTime,
  monthLabel,
  shiftMonth,
  tokenCount,
  totalCost,
} from "../api/usage";
import { useUsageCalls, useUsageSummary } from "../api/useUsage";

/**
 * The AI usage ledger (plan section 9, "Usage tracking"; the MVP's "Monthly usage summary" and
 * Phase 5's "usage ledger and list view"): one UTC month's calls, tokens and estimated cost by
 * provider and task, and the latest calls below. Read only; budgets and warnings are Phase 9.
 * Every text an error shows is fixed: no response body is read.
 */
export function Usage() {
  const { state: session } = useSessionState();
  return (
    <Stack>
      <Title order={2}>Usage</Title>
      <Text c="dimmed" size="sm">
        The AI calls this vault made, with the tokens the provider reported and the cost estimated
        from the price table in the config. Estimates, not a bill.
      </Text>
      {session.status === "signed-in" ? (
        <>
          <MonthSummary />
          <RecentCalls />
        </>
      ) : session.status === "loading" ? (
        <Loader aria-label="Checking access" />
      ) : (
        <Text>{ERROR_TEXT[session.status === "unreachable" ? "unreachable" : "needs-token"]}</Text>
      )}
    </Stack>
  );
}

function Failed({ title, error, retry }: { title: string; error: UsageError; retry: () => void }) {
  return (
    <Alert color="red" title={title}>
      <Stack gap="xs" align="flex-start">
        <Text size="sm">{USAGE_ERROR_TEXT[error]}</Text>
        <Button size="xs" variant="light" onClick={retry}>
          Try again
        </Button>
      </Stack>
    </Alert>
  );
}

/** A month's totals, with previous and next month; the month starts at the current UTC month. */
function MonthSummary() {
  const [month, setMonth] = useState(() => currentMonth(new Date()));
  const previous = shiftMonth(month, -1);
  const next = shiftMonth(month, 1);
  const { state, reload } = useUsageSummary(month);

  return (
    <Stack gap="sm">
      <Group justify="space-between" align="center">
        <Title order={3} id="usage-month">
          {`${monthLabel(month)} (UTC)`}
        </Title>
        <Group gap="xs">
          <Button
            variant="default"
            size="xs"
            disabled={previous === null}
            onClick={() => {
              if (previous !== null) setMonth(previous);
            }}
          >
            Previous month
          </Button>
          <Button
            variant="default"
            size="xs"
            disabled={next === null}
            onClick={() => {
              if (next !== null) setMonth(next);
            }}
          >
            Next month
          </Button>
          <Button
            variant="subtle"
            size="xs"
            onClick={() => {
              setMonth(currentMonth(new Date()));
            }}
          >
            This month
          </Button>
        </Group>
      </Group>
      {state.status === "loading" ? (
        <Loader aria-label="Loading the month's usage" />
      ) : state.status === "error" ? (
        <Failed title="Usage not loaded" error={state.error} retry={reload} />
      ) : state.data.total.calls === 0 ? (
        <Text c="dimmed" role="status">
          No AI calls in this month.
        </Text>
      ) : (
        <>
          <Table.ScrollContainer minWidth={720}>
            <Table striped aria-labelledby="usage-month">
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>Provider</Table.Th>
                  <Table.Th>Task</Table.Th>
                  <Table.Th ta="right">Calls</Table.Th>
                  <Table.Th ta="right">Errors</Table.Th>
                  <Table.Th ta="right">Input tokens</Table.Th>
                  <Table.Th ta="right">Cached tokens</Table.Th>
                  <Table.Th ta="right">Output tokens</Table.Th>
                  <Table.Th ta="right">Estimated cost</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {state.data.groups.map((group) => (
                  <TotalsRow
                    key={`${group.provider}:${group.task}`}
                    provider={PROVIDER_LABEL[group.provider]}
                    task={TASK_LABEL[group.task]}
                    totals={group}
                  />
                ))}
              </Table.Tbody>
              <Table.Tfoot>
                <TotalsRow provider="Total" task="" totals={state.data.total} strong />
              </Table.Tfoot>
            </Table>
          </Table.ScrollContainer>
          <UnknownCostNote totals={state.data.total} />
        </>
      )}
    </Stack>
  );
}

function TotalsRow({
  provider,
  task,
  totals,
  strong = false,
}: {
  provider: string;
  task: string;
  totals: UsageTotals;
  strong?: boolean;
}) {
  const fw = strong ? 600 : undefined;
  return (
    <Table.Tr fw={fw}>
      <Table.Td>{provider}</Table.Td>
      <Table.Td>{task}</Table.Td>
      <Table.Td ta="right">{formatCount(totals.calls)}</Table.Td>
      <Table.Td ta="right">{formatCount(totals.error_calls)}</Table.Td>
      <Table.Td ta="right">{formatCount(totals.input_tokens)}</Table.Td>
      <Table.Td ta="right">{formatCount(totals.cached_tokens)}</Table.Td>
      <Table.Td ta="right">{formatCount(totals.output_tokens)}</Table.Td>
      <Table.Td ta="right">{totalCost(totals)}</Table.Td>
    </Table.Tr>
  );
}

/** Said whenever a cost total leaves calls out, so a partial sum never reads as complete. */
function UnknownCostNote({ totals }: { totals: UsageTotals }) {
  if (totals.unknown_cost_calls === 0) return null;
  const count = totals.unknown_cost_calls;
  return (
    <Alert color="yellow" title="Some costs are unknown">
      <Text size="sm">
        {`${formatCount(count)} ${count === 1 ? "call" : "calls"} used a model with no price in the config, so ${count === 1 ? "its cost is" : "their cost is"} not in the estimate. The cost shown is a lower bound.`}
      </Text>
    </Alert>
  );
}

/** The latest calls of every month, newest first, with **Load more**. */
function RecentCalls() {
  const { state, loadMore, reload } = useUsageCalls();
  return (
    <Stack gap="sm">
      <Title order={3} id="usage-calls">
        Recent calls
      </Title>
      {state.status === "loading" ? (
        <Loader aria-label="Loading the recent calls" />
      ) : state.status === "error" ? (
        <Failed title="Calls not loaded" error={state.error} retry={reload} />
      ) : state.items.length === 0 ? (
        <Text c="dimmed" role="status">
          No AI calls yet.
        </Text>
      ) : (
        <>
          <Table.ScrollContainer minWidth={960}>
            <Table striped aria-labelledby="usage-calls">
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>Time</Table.Th>
                  <Table.Th>Provider</Table.Th>
                  <Table.Th>Task</Table.Th>
                  <Table.Th>Model</Table.Th>
                  <Table.Th>Result</Table.Th>
                  <Table.Th ta="right">Input</Table.Th>
                  <Table.Th ta="right">Cached</Table.Th>
                  <Table.Th ta="right">Output</Table.Th>
                  <Table.Th ta="right">Cost</Table.Th>
                  <Table.Th ta="right">Time taken</Table.Th>
                  <Table.Th ta="right">Documents</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {state.items.map((call) => (
                  <CallRow key={call.id} call={call} />
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
          {state.moreError !== null && (
            <Alert color="red" title="More calls not loaded">
              <Text size="sm">{USAGE_ERROR_TEXT[state.moreError]}</Text>
            </Alert>
          )}
          {state.next !== null ? (
            <Group>
              <Button variant="light" onClick={loadMore} loading={state.loadingMore}>
                Load more
              </Button>
            </Group>
          ) : (
            <Text size="sm" c="dimmed" role="status">
              {state.stranded
                ? "Older calls exist but cannot be listed here."
                : `${formatCount(state.items.length)} ${state.items.length === 1 ? "call" : "calls"} in all.`}
            </Text>
          )}
        </>
      )}
    </Stack>
  );
}

function CallRow({ call }: { call: UsageCall }) {
  return (
    <Table.Tr>
      <Table.Td style={{ whiteSpace: "nowrap" }}>{formatTime(call.created_at)}</Table.Td>
      <Table.Td>{PROVIDER_LABEL[call.provider]}</Table.Td>
      <Table.Td>{TASK_LABEL[call.task]}</Table.Td>
      <Table.Td style={{ overflowWrap: "anywhere" }}>{call.model}</Table.Td>
      <Table.Td>
        {call.status === "ok"
          ? "OK"
          : `Error: ${call.error_kind === null ? "unknown" : ERROR_KIND_LABEL[call.error_kind]}`}
      </Table.Td>
      <Table.Td ta="right">{tokenCount(call.input_tokens)}</Table.Td>
      <Table.Td ta="right">{tokenCount(call.cached_tokens)}</Table.Td>
      <Table.Td ta="right">{tokenCount(call.output_tokens)}</Table.Td>
      <Table.Td ta="right">{callCost(call)}</Table.Td>
      <Table.Td ta="right">{`${formatCount(call.latency_ms)} ms`}</Table.Td>
      <Table.Td ta="right">{formatCount(call.doc_count)}</Table.Td>
    </Table.Tr>
  );
}
