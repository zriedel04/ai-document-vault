import {
  Alert,
  Anchor,
  Badge,
  Blockquote,
  Button,
  Card,
  Checkbox,
  Group,
  Loader,
  Stack,
  Text,
  Textarea,
  Title,
} from "@mantine/core";
import { Link } from "@tanstack/react-router";
import { type SyntheticEvent, useState } from "react";

import {
  ASK_REQUEST_ERROR_TEXT,
  type AskAnswer,
  type AskAnswering,
  type AskCitation,
  type AskSegment,
  type AskSource,
  FINDING_TEXT,
  MAX_QUESTION_CHARS,
  PROVIDER_NAME,
  RETRYABLE_REQUEST_ERRORS,
  STATUS_LABEL,
  type SegmentStatus,
  WITHHELD_TEXT,
  failureText,
  pagesText,
} from "../api/ask";
import { ERROR_TEXT } from "../api/documents";
import { useSessionState } from "../api/session-context";
import { type AskState, useAsk } from "../api/useAsk";
import { parseDocumentSearch } from "./documents-search";

const STATUS_COLOR: Record<SegmentStatus, string> = {
  supported: "green",
  unverified: "yellow",
  unsupported: "red",
  uncited: "gray",
};

// Document and answer text keeps its line breaks and wraps a long word instead of widening the page.
const TEXT_STYLE = { whiteSpace: "pre-wrap", overflowWrap: "anywhere" } as const;

/**
 * Ask the Vault (plan sections 8 to 11, Phase 5): a question, the steps of `POST /api/ask` as they
 * come, then the answer with each citation as the server resolved and checked it, or the failure.
 *
 * Every text from the answer (the model's segments, quotes and note, the passages and their
 * titles) is a React text child, never HTML, and nothing is logged. The question is component
 * state only, never in the address; the form has no action and its field no name. The page says
 * which provider and model the passages were sent to, since they leave this computer.
 */
export function Ask() {
  const { state: session } = useSessionState();
  const { state, ask, cancel, retry } = useAsk();
  const [question, setQuestion] = useState("");
  const [deep, setDeep] = useState(false);
  const running = state.status === "running";
  const signedIn = session.status === "signed-in";

  const submit = (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (running || !signedIn || question.trim() === "") return;
    ask({ question, deep });
  };

  return (
    <Stack>
      <Title order={2}>Ask</Title>
      <Text c="dimmed" size="sm">
        Ask a question about your documents. The best passages are found on this computer, and those
        not marked local only are sent to the AI provider configured for answers, which answers from
        them with citations. The answer comes whole, once its citations are checked.
      </Text>
      <form aria-label="Ask the vault" onSubmit={submit} autoComplete="off">
        <Stack gap="sm">
          <Textarea
            label="Question"
            autoComplete="off"
            spellCheck={false}
            rows={3}
            maxLength={MAX_QUESTION_CHARS}
            value={question}
            disabled={running}
            onChange={(event) => {
              setQuestion(event.currentTarget.value);
            }}
          />
          <Checkbox
            label="Deep answer"
            description="Uses the model configured for deep answers, which costs more."
            checked={deep}
            disabled={running}
            onChange={(event) => {
              setDeep(event.currentTarget.checked);
            }}
          />
          <Group>
            <Button type="submit" disabled={running || !signedIn || question.trim() === ""}>
              Ask
            </Button>
            {running && (
              <Button variant="default" onClick={cancel}>
                Cancel
              </Button>
            )}
          </Group>
        </Stack>
      </form>
      {session.status === "loading" ? (
        <Loader aria-label="Checking access" />
      ) : !signedIn ? (
        <Text>{ERROR_TEXT[session.status === "unreachable" ? "unreachable" : "needs-token"]}</Text>
      ) : (
        <Outcome state={state} retry={retry} />
      )}
    </Stack>
  );
}

function Outcome({ state, retry }: { state: AskState; retry: () => void }) {
  switch (state.status) {
    case "idle":
      return null;
    case "running":
      return (
        <Stack gap="sm">
          {state.answering !== null && <SentTo answering={state.answering} />}
          <Group gap="xs" role="status">
            <Loader size="sm" />
            <Text size="sm">
              {state.stage === "waiting"
                ? "Waiting for the vault. One question is answered at a time."
                : state.stage === "retrieving"
                  ? "Searching the vault for passages."
                  : "Waiting for the answer."}
            </Text>
          </Group>
        </Stack>
      );
    case "cancelled":
      return (
        <Stack gap="sm">
          {state.answering !== null && <SentTo answering={state.answering} />}
          <Text c="dimmed" role="status">
            Cancelled. A question the vault had already started is still answered and recorded in
            Usage, but its answer is not shown.
          </Text>
        </Stack>
      );
    case "error":
      return (
        <Stack gap="sm">
          {state.answering !== null && <SentTo answering={state.answering} />}
          <Failed
            text={ASK_REQUEST_ERROR_TEXT[state.error]}
            retry={RETRYABLE_REQUEST_ERRORS.has(state.error) ? retry : null}
          />
        </Stack>
      );
    case "failed":
      return (
        <Stack gap="sm">
          {state.answering !== null && <SentTo answering={state.answering} />}
          <Failed text={failureText(state.error)} retry={state.error.retryable ? retry : null} />
        </Stack>
      );
    case "answered":
      return <Answer answer={state.answer} />;
  }
}

function Failed({ text, retry }: { text: string; retry: (() => void) | null }) {
  return (
    <Alert color="red" title="The question was not answered">
      <Stack gap="xs" align="flex-start">
        <Text size="sm">{text}</Text>
        {retry !== null && (
          <Button size="xs" variant="light" onClick={retry}>
            Try again
          </Button>
        )}
      </Stack>
    </Alert>
  );
}

/** Where the passages went: shown from the `answering` event on, before the answer arrives. */
function SentTo({ answering }: { answering: AskAnswering }) {
  const passages = `${String(answering.sources)} ${answering.sources === 1 ? "passage" : "passages"}`;
  return (
    <Alert color="blue" title="Sent to the AI provider" role="note">
      <Text size="sm" style={{ overflowWrap: "anywhere" }}>
        {answering.provider === "fake"
          ? `${passages} went to ${PROVIDER_NAME.fake}, model ${answering.model}. Nothing left this computer.`
          : `${passages} from your vault went to ${PROVIDER_NAME[answering.provider]}, model ${answering.model}.`}
      </Text>
    </Alert>
  );
}

function Answer({ answer }: { answer: AskAnswer }) {
  if (answer.outcome !== "answered") {
    return (
      <Alert color="yellow" title="Not enough evidence" role="status">
        <Text size="sm">
          {answer.outcome === "no_passages"
            ? "No passage in the vault matches this question, so no model was asked."
            : "Every passage found is kept on this computer, so no model was asked."}
        </Text>
        <Withheld answer={answer} />
      </Alert>
    );
  }
  const byLabel = new Map(answer.sources.map((source) => [source.label, source]));
  return (
    <Stack>
      <SentTo
        answering={{
          provider: answer.provider,
          model: answer.model,
          sources: answer.sources.length,
        }}
      />
      {answer.insufficient_evidence && (
        <Alert color="yellow" title="Not enough evidence">
          <Text size="sm" style={TEXT_STYLE}>
            {answer.missing !== null && answer.missing.trim() !== ""
              ? answer.missing
              : "The passages found do not answer the question."}
          </Text>
        </Alert>
      )}
      {answer.segments.length > 0 && (
        <Stack gap="sm">
          <Title order={3} id="ask-answer">
            Answer
          </Title>
          <Stack
            gap="sm"
            component="ol"
            aria-labelledby="ask-answer"
            style={{ listStyle: "none", padding: 0, margin: 0 }}
          >
            {answer.segments.map((segment, position) => (
              <Segment key={position} segment={segment} sources={byLabel} />
            ))}
          </Stack>
        </Stack>
      )}
      {answer.findings.length > 0 && (
        <Alert color="gray" title="Citation checks">
          <Stack gap={4} component="ul" style={{ margin: 0, paddingLeft: "1.2em" }}>
            {answer.findings.map((finding, position) => (
              <Text size="sm" component="li" key={position}>
                {FINDING_TEXT[finding.code]}
              </Text>
            ))}
          </Stack>
        </Alert>
      )}
      <Sources sources={answer.sources} />
      <Withheld answer={answer} />
    </Stack>
  );
}

function Segment({
  segment,
  sources,
}: {
  segment: AskSegment;
  sources: ReadonlyMap<string, AskSource>;
}) {
  return (
    <Card withBorder component="li">
      <Group gap="xs" align="flex-start" wrap="nowrap">
        <Badge color={STATUS_COLOR[segment.status]} variant="light" style={{ flexShrink: 0 }}>
          {STATUS_LABEL[segment.status]}
        </Badge>
        <Text c={segment.status === "uncited" ? "dimmed" : undefined} style={TEXT_STYLE}>
          {segment.text}
        </Text>
      </Group>
      {segment.quote !== null && segment.quote.trim() !== "" && (
        <Blockquote mt="sm" p="xs" color="gray">
          <Text size="sm" style={TEXT_STYLE}>
            {segment.quote}
          </Text>
        </Blockquote>
      )}
      {segment.citations.length > 0 && (
        <Stack gap={4} mt="sm" component="ul" style={{ listStyle: "none", padding: 0, margin: 0 }}>
          {segment.citations.map((citation, position) => (
            <Citation key={position} citation={citation} source={sources.get(citation.label)} />
          ))}
        </Stack>
      )}
    </Card>
  );
}

/** A citation: its label, the document's title linking to its page, the pages and the check. */
function Citation({ citation, source }: { citation: AskCitation; source: AskSource | undefined }) {
  return (
    <Group component="li" gap="xs" wrap="wrap" align="baseline">
      <Badge variant="outline" color="gray">
        {citation.label}
      </Badge>
      <DocumentLink documentId={citation.document_id} page={citation.page_start}>
        {source?.title ?? "Document"}
      </DocumentLink>
      <Text size="sm" c="dimmed">
        {pagesText(citation.page_start, citation.page_end)}
      </Text>
      <Badge variant="light" color={citation.verified ? "green" : "red"}>
        {citation.verified ? "Quote found" : "Quote not found"}
      </Badge>
    </Group>
  );
}

/** The document's page, opened at `page` for a PDF (the address holds only the page number). */
function DocumentLink({
  documentId,
  page,
  children,
}: {
  documentId: string;
  page: number;
  children: string;
}) {
  return (
    <Anchor
      renderRoot={(props) => (
        <Link
          {...props}
          to="/documents/$documentId"
          params={{ documentId }}
          search={parseDocumentSearch({ page })}
        />
      )}
      size="sm"
      fw={500}
      style={{ overflowWrap: "anywhere" }}
    >
      {children}
    </Anchor>
  );
}

/** Every passage sent to the model, exactly as it was sent (what the AI saw). */
function Sources({ sources }: { sources: readonly AskSource[] }) {
  if (sources.length === 0) return null;
  return (
    <Stack gap="sm">
      <Title order={3} id="ask-sources">
        {`Passages sent (${String(sources.length)})`}
      </Title>
      <Stack
        gap="xs"
        component="ol"
        aria-labelledby="ask-sources"
        style={{ listStyle: "none", padding: 0, margin: 0 }}
      >
        {sources.map((source) => (
          <Card withBorder component="li" key={source.label} padding="sm">
            <Group gap="xs" wrap="wrap" align="baseline">
              <Badge variant="outline" color="gray">
                {source.label}
              </Badge>
              <DocumentLink documentId={source.document_id} page={source.page_start}>
                {source.title}
              </DocumentLink>
              <Text size="sm" c="dimmed">
                {pagesText(source.page_start, source.page_end)}
              </Text>
              {!source.cited && (
                <Badge variant="light" color="gray">
                  Not cited
                </Badge>
              )}
            </Group>
            {source.section_path.length > 0 && (
              <Text size="xs" c="dimmed" mt={4} style={{ overflowWrap: "anywhere" }}>
                {source.section_path.join(" › ")}
              </Text>
            )}
            <details>
              <summary>
                <Text size="sm" component="span">
                  Show the passage
                </Text>
              </summary>
              <Text size="sm" mt="xs" style={TEXT_STYLE}>
                {source.text}
              </Text>
            </details>
          </Card>
        ))}
      </Stack>
    </Stack>
  );
}

/** The passages the egress gate kept on this computer, and why, as counts by reason. */
function Withheld({ answer }: { answer: AskAnswer }) {
  if (answer.withheld.length === 0) return null;
  const counts = new Map<keyof typeof WITHHELD_TEXT, number>();
  for (const entry of answer.withheld)
    counts.set(entry.reason, (counts.get(entry.reason) ?? 0) + 1);
  return (
    <Stack gap={4} mt="xs">
      <Text size="sm">Kept on this computer, not sent:</Text>
      <Stack gap={2} component="ul" style={{ margin: 0, paddingLeft: "1.2em" }}>
        {[...counts].map(([reason, count]) => (
          <Text size="sm" component="li" key={reason}>
            {`${String(count)} ${count === 1 ? "passage" : "passages"}: ${WITHHELD_TEXT[reason]}`}
          </Text>
        ))}
      </Stack>
    </Stack>
  );
}
