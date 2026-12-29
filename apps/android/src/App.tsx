import { ToolSteps } from "../../../shared/chat/ToolSteps";
import { startTool, endTool, toolItems } from "../../../shared/chat/turn";
import { useLayoutEffect } from "react";
import { readHistoryWindow } from "../../../shared/chat/history";
import { Icon, Welcome } from "../../../shared/ui/Elements";
import { sha256 } from "@noble/hashes/sha2.js";
import { sendsMessage } from "../../../shared/chat/composer";
import { randomId } from "../../../shared/randomId";
import { AttachmentComposer, AttachmentCards, type Attachment } from "../../../shared/chat/attachments";
import { saveChatAttachment } from "./work/chatFiles";
import ReminderInbox from "./ReminderInbox";
import { apiFetch as attachmentApiFetch, getToken as attachmentToken } from "./api/auth";
const attachmentFetch = (path: string, init?: RequestInit) => attachmentApiFetch(path, init);
import { App as CapacitorApp } from "@capacitor/app";
import { workCardsFrom } from "../../../shared/work/types";
import { useConversationBootstrap } from "../../../shared/chat/useConversationBootstrap";
import { ToolTrustControl } from "../../../shared/settings/ToolTrustControl";
import WorkCenter from "./work/WorkCenter";
import { useCallback, useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  ChatApiError,
  type ChatMessage,
  type ExecutionStatus,
  type ThreadHistoryMessage,
  approvalsFromCards,
  getCurrentConversation,
  getExecutionStatus,
  getThreadMessages,
  hasBackendConfig,
  interruptTurn,
  respondApproval,
  streamMessage,
  subscribeThreadEvents,
} from "./api/chat";
import { appConfig } from "./config";
import LoginScreen from "./LoginScreen";
import { AUTH_EXPIRED_EVENT, getAuthStatus, getMe, getToken, logout } from "./api/auth";

type Theme = "light" | "dark";

interface StoredChat {
  threadId?: string;
  messages?: ChatMessage[];
}

function messageId(): string {
  try {
    return randomId();
  } catch {
    return `message-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  }
}

function loadChat(owner: string): Required<StoredChat> {
  try {
    const value = JSON.parse(localStorage.getItem(appConfig.storageKey) || "{}") as StoredChat & { owner?: string };
    if (value.owner !== owner) return { threadId: "", messages: [] };
    return {
      threadId: value.threadId || "",
      messages: (value.messages || []).filter(
        (message) => (message.content || message.toolCalls?.length || message.workCards?.length || message.approvals?.length) && (message.role === "user" || message.role === "assistant"),
      ).slice(-200),
    };
  } catch {
    return { threadId: "", messages: [] };
  }
}

function initialTheme(): Theme {
  const stored = localStorage.getItem(appConfig.themeKey);
  if (stored === "light" || stored === "dark") return stored;
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function SunIcon() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2v2m0 16v2M4.93 4.93l1.42 1.42m11.3 11.3 1.42 1.42M2 12h2m16 0h2M4.93 19.07l1.42-1.42m11.3-11.3 1.42-1.42" />
    </svg>
  );
}

function MoonIcon() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <path d="M20.7 15.1A8.5 8.5 0 0 1 8.9 3.3 8.5 8.5 0 1 0 20.7 15.1Z" />
    </svg>
  );
}

function SendIcon() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <path d="m4 12 16-8-6.2 16-2.2-6.2L4 12Z" />
      <path d="m11.6 13.8 4-4" />
    </svg>
  );
}

function StopIcon() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <rect x="7" y="7" width="10" height="10" rx="2" />
    </svg>
  );
}

/** 服务器历史是事实来源：本地缓存只用于展示加速，启动时一律以服务端覆盖。 */
function historyToMessages(messages: ThreadHistoryMessage[]): ChatMessage[] {
  return messages
    .map((message) => ({
      id: message.event_id || messageId(),
      role: message.role === "user" ? "user" as const : "assistant" as const,
      content: message.content,
      attachments: message.attachments,
      toolCalls: toolItems(message.tool_calls),
      approvals: approvalsFromCards(Array.isArray(message.action_cards) ? message.action_cards : []),
      workCards: workCardsFrom(Array.isArray(message.action_cards) ? message.action_cards : []),
    }))
    .filter((message) => message.content || message.toolCalls?.length || (message.approvals?.length ?? 0) > 0 || (message.workCards?.length ?? 0) > 0);
}

export function ChatApp({ username, onLogout, active, onOpenWork }: { username: string; onLogout: () => void; active: boolean; onOpenWork: (id: string) => void }) {
  const owner = JSON.stringify([appConfig.backendBaseUrl, username]);
  const [initialChat] = useState(() => loadChat(owner));
  const [messages, setMessages] = useState<ChatMessage[]>(initialChat.messages);
  // localStorage 仅作为展示缓存：启动阶段 Thread 权威来源是服务器。
  const [threadId, setThreadId] = useState("");
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [attachmentBlocked, setAttachmentBlocked] = useState(false);
  const pendingTurnRef = useRef<{ key: string; id: string } | null>(null);
  const [attachmentRecovery, setAttachmentRecovery] = useState(0);
  const [attachmentKey, setAttachmentKey] = useState(0);
  const attachmentChanged = useCallback((files: Attachment[], blocked: boolean) => { setAttachments(files); setAttachmentBlocked(blocked); }, []);
  const [input, setInput] = useState("");
  const [theme, setTheme] = useState<Theme>(initialTheme);
  const [streaming, setStreaming] = useState(false);
  const [error, setError] = useState("");
  const [approvalBusyId, setApprovalBusyId] = useState("");
  /** 服务端线程级执行状态：idle / running（可中断）/ busy（后台占用）。 */
  const [execState, setExecState] = useState<"idle" | "running" | "busy">("idle");
  const [remoteRunning, setRemoteRunning] = useState(false);
  /** 远端 Turn 是否仍活跃：只在 idle 时清除（interrupting 不清除）。 */
  const remoteTurnActiveRef = useRef(false);
  const [stopping, setStopping] = useState(false);
  const abortRef = useRef<AbortController | null>(null);
  const streamingRef = useRef(false);
  /** 本地流结束后合并执行连接快照/远端结束触发的历史刷新。 */
  const historyRefreshPendingRef = useRef(false);
  const activeTurnRecordIdRef = useRef("");
  const scrollRef = useRef<HTMLDivElement>(null);
  const [readingHistory, setReadingHistory] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const configured = hasBackendConfig();

  /** 用服务端状态收敛发送/停止按钮（初始化、WS 广播、重连共用）。 */
  const applyStatus = useCallback((status: ExecutionStatus) => {
    setExecState(status.state);
    if (status.state === "running" && status.active_turn?.turn_record_id) {
      activeTurnRecordIdRef.current = status.active_turn.turn_record_id;
      // interrupting 只影响提示文案，不能清除「远端仍活跃」标记。
      const remote = !streamingRef.current;
      if (remote) remoteTurnActiveRef.current = true;
      setRemoteRunning(remote);
    } else if (status.state === "idle") {
      activeTurnRecordIdRef.current = "";
      remoteTurnActiveRef.current = false;
      setRemoteRunning(false);
    } else {
      activeTurnRecordIdRef.current = "";
      setRemoteRunning(false);
    }
  }, []);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
    localStorage.setItem(appConfig.themeKey, theme);
    const themeColor = getComputedStyle(document.documentElement).getPropertyValue("--color-bg").trim();
    document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')?.setAttribute("content", themeColor);
  }, [theme]);

  useEffect(() => {
    if (!threadId || streaming) return;
    try {
      localStorage.setItem(
        appConfig.storageKey,
        JSON.stringify({ owner, threadId, messages: messages.filter((message) => message.content || message.toolCalls?.length || message.workCards?.length || message.approvals?.length).slice(-200) }),
      );
    } catch {
      // Storage exhaustion must never interrupt a conversation.
    }
  }, [messages, threadId, owner, streaming]);

  useEffect(() => {
    const element = scrollRef.current;
    if (element && active && !readingHistory) element.scrollTop = element.scrollHeight;
  }, [active, messages, readingHistory]);

  useEffect(() => () => abortRef.current?.abort(), []);

  const historyWindow = useRef<{ thread: string; cursor: number | null; expanded: boolean; revision?: number } | null>(null);
  const historyVersion = useRef(0);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const previousHeight = useRef<number | null>(null);
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (el && previousHeight.current !== null) {
      el.scrollTop += el.scrollHeight - previousHeight.current;
      previousHeight.current = null;
    }
  }, [messages]);

  const readHistory = useCallback(async (tid: string) => {
    const version = ++historyVersion.current;
    const prev = historyWindow.current;
    const expanded = prev?.thread === tid && prev.expanded;
    const page = await readHistoryWindow(
      (before, from) => getThreadMessages(tid, before, from), expanded ? prev.cursor : undefined,
    );
    if (version !== historyVersion.current) return;
    historyWindow.current = { thread: tid, cursor: page.cursor, revision: page.revision, expanded };
    setMessages(historyToMessages(page.messages));
  }, []);

  async function loadOlder() {
    const prev = historyWindow.current;
    if (!prev || prev.cursor === null || prev.thread !== threadId || loadingOlder || streamingRef.current) return;
    const version = ++historyVersion.current;
    setLoadingOlder(true);
    try {
      const page = await getThreadMessages(threadId, prev.cursor);
      if (version !== historyVersion.current) return;
      if (page.visibility_revision !== prev.revision) {
        await readHistory(threadId);
        return;
      }
      const older = historyToMessages(page.messages);
      historyWindow.current = { ...prev, cursor: page.next_cursor, expanded: true };
      previousHeight.current = scrollRef.current?.scrollHeight ?? null;
      setReadingHistory(true);
      setMessages(current => [...older, ...current]);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "读取历史失败");
    } finally {
      setLoadingOlder(false);
    }
  }

  /** 启动握手 / stale 恢复：current Thread → 服务器历史 → 执行状态。 */
  const syncConversation = useCallback(async (): Promise<boolean> => {
    try {
      const tid = await getCurrentConversation();
      if (!tid) throw new Error("未取得当前对话");
      await readHistory(tid);
      applyStatus(await getExecutionStatus(tid));
      setThreadId(tid);
      setError("");
      return true;
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "对话恢复失败");
      return false;
    }
  }, [applyStatus, readHistory]);

  const { ready: conversationReady, failed: syncFailed, retry: retryConversation } =
    useConversationBootstrap(configured, syncConversation);

  /** 以服务器历史为准刷新消息（其他设备结束/取消后调用）。 */
  const refreshHistory = useCallback(async () => {
    if (!threadId) return;
    try {
      await readHistory(threadId);
    } catch {
      // 历史刷新失败不打断当前会话，下一次操作会再次对齐。
    }
  }, [threadId, readHistory]);

  // 订阅线程 WebSocket：其他设备开始执行/结束/取消时同步按钮状态。
  useEffect(() => {
    if (!conversationReady || !threadId || !active) return;
    return subscribeThreadEvents(threadId, (status, { initialSnapshot }) => {
      const hadRemoteTurn = remoteTurnActiveRef.current;
      applyStatus(status);
      if (initialSnapshot || (status.state === "idle" && hadRemoteTurn)) {
        if (streamingRef.current) {
          historyRefreshPendingRef.current = true;
        } else {
          void refreshHistory();
        }
      }
    }, event => {
      if (event.type === "new_message" || event.type === "approval_updated") {
        if (streamingRef.current) historyRefreshPendingRef.current = true;
        else void refreshHistory();
      }
    });
  }, [active, applyStatus, conversationReady, refreshHistory, threadId]);

  const resizeTextarea = useCallback(() => {
    const element = textareaRef.current;
    if (!element) return;
    element.style.height = "0px";
    element.style.height = `${Math.min(element.scrollHeight, 132)}px`;
  }, []);

  useEffect(resizeTextarea, [input, resizeTextarea]);

  /** 停止：走服务端中断（持久化取消信号），不本地 abort，等收口广播/事件。 */
  const stopStreaming = async () => {
    if (!threadId || stopping) return;
    setStopping(true);
    setError("");
    try {
      await interruptTurn(threadId, activeTurnRecordIdRef.current || undefined);
      try {
        applyStatus(await getExecutionStatus(threadId));
      } catch {
        // 状态查询失败时保留现有状态，WS 广播会继续收敛。
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "停止失败，请稍后重试");
    } finally {
      setStopping(false);
    }
  };

  const handleApproval = async (approvalId: string, action: "approve" | "deny") => {
    if (!approvalId || approvalBusyId) return;
    setApprovalBusyId(approvalId);
    setError("");
    setMessages((current) => current.map((message) => ({
      ...message,
      approvals: message.approvals?.map((approval) => (
        approval.approvalId === approvalId ? { ...approval, status: "executing" } : approval
      )),
    })));
    try {
      const response = await respondApproval(approvalId, action);
      setMessages((current) => current.map((message) => ({
        ...message,
        approvals: message.approvals?.map((approval) => (
          approval.approvalId === approvalId
            ? {
              ...approval,
              status: response.action,
              result: response.tool_result,
              error: response.error ?? undefined,
            }
            : approval
        )),
      })));
      if (response.error) setError(response.error);
    } catch (cause) {
      setMessages((current) => current.map((message) => ({
        ...message,
        approvals: message.approvals?.map((approval) => (
          approval.approvalId === approvalId ? { ...approval, status: "pending" } : approval
        )),
      })));
      setError(cause instanceof Error ? cause.message : "审批失败，请稍后重试");
    } finally {
      setApprovalBusyId("");
    }
  };

  const send = async () => {
    const content = input.trim() || (attachments.length ? "请阅读附件。" : "");
    if (attachmentBlocked) return;
    if (!content || streamingRef.current || !configured || !conversationReady) return;
    if (execState !== "idle") {
      // 忙状态下的消息不排队、不落库。
      setError(execState === "busy" ? "后台任务处理中，请稍候" : "Agent 正在回复，请稍候");
      return;
    }

    const draftKey = JSON.stringify([threadId, content, attachments.map(file => file.id).sort()]);
    if (pendingTurnRef.current?.key !== draftKey) pendingTurnRef.current = { key: draftKey, id: randomId() };
    setReadingHistory(false);
    const userMessage: ChatMessage = { id: messageId(), role: "user", content, attachments };
    const replyId = messageId();
    const replyPlaceholder: ChatMessage = { id: replyId, role: "assistant", content: "" };
    const controller = new AbortController();
    abortRef.current = controller;
    setError("");
    setExecState("running");
    setRemoteRunning(false);
    activeTurnRecordIdRef.current = "";
    setStreaming(true);
    historyVersion.current++;
    streamingRef.current = true;
    setMessages((current) => [...current, userMessage, replyPlaceholder]);

    /** 是否已收到 started（服务端已创建 Turn）；用于区分「未落库的 Busy」回滚。 */
    let started = false;
    let statusSynced = false;

    try {
      const result = await streamMessage(
        content,
        threadId || undefined,
        {
          onStarted: (nextThreadId, turnRecordId) => {
            started = true;
            pendingTurnRef.current = null;

            setThreadId(nextThreadId);
            activeTurnRecordIdRef.current = turnRecordId;
          },
          onToken: (token) => {
            setMessages((current) => current.map((message) => (
              message.id === replyId ? { ...message, content: message.content + token } : message
            )));
          },
          onToolCall: (id, name, params) => setMessages(current => current.map(message =>
            message.id === replyId ? startTool(message, id, name, params) : message)),
          onToolResult: (id, name, output, status) => setMessages(current => current.map(message =>
            message.id === replyId ? endTool(message, id, name, output, status) : message)),
        },
        controller.signal,
        attachments.map(file => file.id),
        pendingTurnRef.current.id,
      );
      pendingTurnRef.current = null;
      setInput(""); setAttachmentKey(key => key + 1); setAttachments([]);
      if (result.cancelled) {
        // 服务端已丢弃本轮用户消息：本地移除乐观气泡并恢复服务器历史。
        setMessages((current) => current.filter(
          (message) => message.id !== userMessage.id && message.id !== replyId,
        ));
        await readHistory(result.threadId || threadId);
      } else {
        setThreadId(result.threadId);
        setMessages((current) => current.map((message) => (
          message.id === replyId
            ? { ...message, content: result.reply || message.content, toolCalls: result.toolCalls?.length ? result.toolCalls : message.toolCalls, approvals: result.approvals, workCards: result.workCards }
            : message
        )));
      }
    } catch (cause) {
      if (cause instanceof ChatApiError && cause.draftRecoverable) {
        setInput(content); setAttachments([]); setAttachmentBlocked(true);
        setAttachmentRecovery(value => value + 1); pendingTurnRef.current = null;
      } else if (started) { setInput(""); setAttachmentKey(key => key + 1); setAttachments([]); }
      const errorCode = cause instanceof ChatApiError ? cause.code : "";
      const busyBeforeStart = !started && errorCode === "turn_in_progress";
      const staleBeforeStart = !started && errorCode === "stale_thread_id";
      if (!controller.signal.aborted) {
        if (busyBeforeStart || staleBeforeStart) {
          // 服务端未创建 Turn / 已切换到新 Thread：撤回两个乐观气泡并恢复输入。
          setMessages((current) => current.filter(
            (message) => message.id !== userMessage.id && message.id !== replyId,
          ));
          setInput((current) => (current.trim() ? current : content));
          setError(
            staleBeforeStart ? "对话已切换，正在重新同步…" : "Agent 正在回复，请稍候",
          );
          if (staleBeforeStart) {
            await retryConversation();
            historyRefreshPendingRef.current = false;
          } else {
            try {
              applyStatus(await getExecutionStatus(threadId));
            } catch {
              // 状态查询失败时保留提示，后续 WS 广播会恢复按钮。
            }
          }
          statusSynced = true;
        } else if (!started) {
          // 未收到 started：服务端没有创建本轮 Turn，撤回两个乐观气泡并恢复输入。
          setMessages((current) => current.filter(
            (message) => message.id !== userMessage.id && message.id !== replyId,
          ));
          setInput((current) => (current.trim() ? current : content));
          setError(cause instanceof Error ? cause.message : "发送失败，请稍后重试");
          await refreshHistory();
          try {
            applyStatus(await getExecutionStatus(threadId));
          } catch {
            // 状态查询失败时保留现有提示。
          }
          statusSynced = true;
        } else {
          setError(cause instanceof Error ? cause.message : "发送失败，请稍后重试");
          setMessages((current) => current.filter(
            (message) => message.id !== replyId || Boolean(message.content),
          ));
        }
      } else {
        // 停止发生在首个 token 之前时，移除空白占位气泡；已有内容则保留。
        setMessages((current) => current.filter(
          (message) => message.id !== replyId || Boolean(message.content),
        ));
      }
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      setStreaming(false);
      streamingRef.current = false;
      if (historyRefreshPendingRef.current) {
        historyRefreshPendingRef.current = false;
        await refreshHistory();
      }
      // 结束后重新读取服务端状态：后台 GoalDecision 可能已接手，不能盲置 idle。
      if (!controller.signal.aborted && !statusSynced) {
        try {
          applyStatus(await getExecutionStatus(threadId));
        } catch {
          setExecState("idle");
        }
      }
    }
  };

  return (
    <div className="app-shell">
      <header className="app-header">
        <div className="brand">
          <img src="./aiive-logo.png" alt="" className="brand-logo" />
          <div className="brand-copy">
            <strong>AIive</strong>
            <span className={conversationReady ? "connection online" : "connection unconfigured"}>
              <i aria-hidden="true" />
              {!configured ? "未配置" : syncFailed ? "同步失败" : conversationReady ? "已同步" : "同步中"}
            </span>
          </div>
        </div>
        <div className="header-actions">
          <ToolTrustControl apiFetch={attachmentApiFetch} />
          <span className="account-chip" title={username}>{username}</span>
          <button
            type="button"
            className="icon-button"
            onClick={onLogout}
            aria-label="退出登录"
            title="退出登录"
          >
            <Icon name="logout" />
          </button>
          <button
            type="button"
            className="icon-button"
            onClick={() => setTheme((current) => current === "dark" ? "light" : "dark")}
            aria-label={theme === "dark" ? "切换到浅色主题" : "切换到深色主题"}
            title={theme === "dark" ? "浅色主题" : "深色主题"}
          >
            {theme === "dark" ? <SunIcon /> : <MoonIcon />}
          </button>
        </div>
      </header>

      <main className="conversation" ref={scrollRef} onScroll={({ currentTarget: el }) => {
        // Leave a reader in place during streaming, resume following within one line of the end.
        setReadingHistory(el.scrollHeight - el.clientHeight - el.scrollTop > 24);
      }}>
        <div className="message-list">
          {historyWindow.current?.cursor != null && <button type="button" className="load-older"
            disabled={loadingOlder || streaming} onClick={() => void loadOlder()}>
            {loadingOlder ? "加载中…" : "加载更早消息"}
          </button>}
          {messages.length === 0 && (
            <Welcome onPick={conversationReady && !input && execState === "idle" ? text => {
              setInput(text);
              textareaRef.current?.focus();
            } : undefined} />
          )}

          {messages.map((message) => (
            <article key={message.id} className={`message-row ${message.role}`}>
              {message.role === "assistant" && (
                <img src="./aiive-logo.png" alt="" className="message-avatar" />
              )}
              <div className={`message-stack ${message.role}`}>
                <div className={`message-bubble ${message.role}`}>
                  <AttachmentCards hashBytes={sha256} attachments={message.attachments} fetcher={attachmentFetch} nativeSave={saveChatAttachment} />
                  <ToolSteps calls={message.toolCalls} renderText={text => (
                    <div className="markdown"><ReactMarkdown remarkPlugins={[remarkGfm]}>{text}</ReactMarkdown></div>
                  )} />
                  {message.role === "assistant" && !message.toolCalls?.length && !message.content && streaming ? (
                    <span className="typing" aria-label="正在回复">
                      <i /><i /><i />
                    </span>
                  ) : message.role === "assistant" && !streaming ? (
                    <div className="markdown">
                      <ReactMarkdown remarkPlugins={[remarkGfm]}>{message.content}</ReactMarkdown>
                    </div>
                  ) : (
                    <span className="plain-message">{message.content}</span>
                  )}
                </div>
                {message.workCards?.map(card => <section className="mobile-work-card-chat" key={card.taskId}><strong>{card.title}</strong><p>{card.summary}</p><button onClick={() => onOpenWork(card.taskId)}>查看工作</button></section>)}
                {message.approvals?.map((approval) => {
                  const busy = approval.status === "executing" || approvalBusyId === approval.approvalId;
                  const pending = approval.status === "pending";
                  const stateLabel = busy ? "执行中…"
                    : pending ? "等待确认"
                      : approval.status === "succeeded" ? "执行成功"
                        : approval.status === "denied" ? "已拒绝"
                          : approval.status === "interrupted_unknown" ? "结果未知"
                            : "执行失败";
                  return (
                    <section className="approval-card" key={approval.approvalId}>
                      <div className="approval-title">
                        <strong>需要确认：{approval.toolName}</strong>
                        <span>{stateLabel}</span>
                      </div>
                      <pre>{JSON.stringify(approval.params, null, 2)}</pre>
                      {approval.result !== undefined && (
                        <pre>{typeof approval.result === "string" ? approval.result : JSON.stringify(approval.result, null, 2)}</pre>
                      )}
                      {approval.error && <p className="approval-error">{approval.error}</p>}
                      {pending && (
                        <div className="approval-actions">
                          <button
                            type="button"
                            className="approve"
                            disabled={Boolean(approvalBusyId)}
                            onClick={() => void handleApproval(approval.approvalId, "approve")}
                          >确认执行</button>
                          <button
                            type="button"
                            disabled={Boolean(approvalBusyId)}
                            onClick={() => void handleApproval(approval.approvalId, "deny")}
                          >拒绝</button>
                        </div>
                      )}
                    </section>
                  );
                })}
              </div>
            </article>
          ))}
        </div>
      </main>

      <footer className="composer-area">
        {readingHistory && <button className="jump-latest" onClick={() => setReadingHistory(false)}>
          <Icon name="send" size={16} />回到底部
        </button>}
        <div className="composer-inner">
          {error && (
            <div className="error-banner">
              <span role="alert">{error}</span>
              {syncFailed && <button type="button" onClick={() => void retryConversation()}>重新同步对话</button>}
            </div>
          )}
          {conversationReady && execState !== "idle" && (
            <div className="status-banner" role="status">
              {execState === "busy"
                ? "后台任务处理中，请稍候…"
                : remoteRunning ? "Agent 正在其他设备回复…" : "Agent 正在回复…"}
            </div>
          )}
          <div className="mobile-compose-box">
            <AttachmentComposer pasteTarget={textareaRef} key={attachmentKey} recovery={attachmentRecovery} fetcher={attachmentFetch} readCredential={attachmentToken} uploadUrl={`${appConfig.backendBaseUrl}/api/attachments`} disabled={!conversationReady || execState !== "idle"} onChange={attachmentChanged} />
          <div className={`composer ${streaming ? "is-streaming" : ""}`}>
            <textarea
              ref={textareaRef}
              rows={1}
              value={input}
              disabled={!conversationReady || streaming || execState !== "idle" || !configured}
              onChange={(event) => setInput(event.target.value)}
              onKeyDown={(event) => {
                if (sendsMessage(event.nativeEvent)) {
                  event.preventDefault();
                  void send();
                }
              }}
              placeholder={
                !configured ? "请先配置服务器地址" : conversationReady ? "发消息…" : syncFailed ? "对话同步失败" : "正在同步对话…"
              }
              aria-label="消息"
            />
            <button
              type="button"
              className={execState === "running" ? "send-button stop" : "send-button"}
              onClick={execState === "running" ? () => void stopStreaming() : send}
              disabled={
                !conversationReady
                || execState === "busy"
                || stopping
                || (execState === "idle" && (attachmentBlocked || (!input.trim() && !attachments.length) || !configured))
              }
              aria-label={
                execState === "running" ? "停止生成" : execState === "busy" ? "处理中" : "发送消息"
              }
            >
              {execState === "running" ? <StopIcon /> : <SendIcon />}
            </button>
          </div>
          </div>
        </div>
      </footer>
    </div>
  );
}


export function MobileShell({ username, onLogout }: { username: string; onLogout: () => void }) {
  const [tab, setTab] = useState<"chat" | "work" | "reminders">("chat");
  const [task, setTask] = useState("");
  useEffect(() => {
    const subscription = CapacitorApp.addListener("appStateChange", ({ isActive }) => {
      if (isActive) window.dispatchEvent(new Event("aiive:resume"));
    });
    return () => { void subscription.then(listener => listener.remove()); };
  }, []);
  return <div className="mobile-tabs-shell">
    <div className="mobile-chat-container" hidden={tab !== "chat"}>
      <ChatApp username={username} onLogout={onLogout} active={tab === "chat"} onOpenWork={id => { setTask(id); setTab("work"); }} />
    </div>
    {tab === "work" && <WorkCenter key={task} taskId={task} />}
    {tab === "reminders" && <ReminderInbox />}
    <nav className="mobile-tabs" aria-label="底部导航">
      <button aria-current={tab === "chat"} onClick={() => setTab("chat")}><Icon name="chat" size={21} />对话</button>
      <button aria-current={tab === "work"} onClick={() => { setTask(""); setTab("work"); }}><Icon name="tasks" size={21} />工作</button>
      <button aria-current={tab === "reminders"} onClick={() => setTab("reminders")}><Icon name="notifs" size={21} />提醒</button>
    </nav>
  </div>;
}

/**
 * 应用入口（V49）：先确定认证状态，再决定渲染登录界面还是聊天界面。
 * - 未初始化：显示一次性创建所有者账号表单
 * - 已初始化且本地有有效 Token：直接进入聊天
 * - 任意受保护请求返回 401：清除凭证并回到登录界面（不无限重试）
 */
export default function App() {
  const [phase, setPhase] = useState<"loading" | "anonymous" | "authenticated">("loading");
  useEffect(() => {
    if (phase !== "authenticated") document.documentElement.dataset.theme = initialTheme();
  }, [phase]);
  const [initialized, setInitialized] = useState(true);
  const [username, setUsername] = useState("");

  useEffect(() => {
    let cancelled = false;
    const bootstrap = async () => {
      try {
        const status = await getAuthStatus();
        if (cancelled) return;
        setInitialized(status.initialized);
        if (!status.initialized || !getToken()) {
          setPhase("anonymous");
          return;
        }
        const me = await getMe();
        if (cancelled) return;
        setUsername(me.username);
        setPhase("authenticated");
      } catch {
        if (!cancelled) setPhase("anonymous");
      }
    };
    void bootstrap();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const handler = () => {
      setUsername("");
      setPhase("anonymous");
    };
    window.addEventListener(AUTH_EXPIRED_EVENT, handler);
    return () => window.removeEventListener(AUTH_EXPIRED_EVENT, handler);
  }, []);

  if (phase === "loading") {
    return (
      <div className="auth-shell">
        <p className="auth-hint">正在验证登录状态…</p>
      </div>
    );
  }

  if (phase === "anonymous") {
    return (
      <LoginScreen
        initialized={initialized}
        onAuthenticated={(name) => {
          setUsername(name);
          setPhase("authenticated");
        }}
        onInitialized={() => setInitialized(true)}
      />
    );
  }

  return (
    <MobileShell
      username={username}
      onLogout={() => {
        logout();
        setUsername("");
        setPhase("anonymous");
      }}
    />
  );
}
