import createFetchClient, { createQuerySerializer, type FetchResponse, type MaybeOptionalInit, type Middleware } from "openapi-fetch";
import createQueryHooks, { type OpenapiQueryClient } from "openapi-react-query";
import type { MediaType, PathsWithMethod, RequiredKeysOf } from "openapi-typescript-helpers";
import { createContext, useContext } from "react";
import type { components, paths } from "./api-schema";

/** The server refused the key (401). The page has already been told to show the sign-in form. */
export class AuthError extends Error {}

/** A reply other than 2xx or 401, with its status (404: not found). */
export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status: number,
  ) {
    super(message);
  }
}

export type Schemas = components["schemas"];
// POST /inference: generated from the task contracts (npm run gen:api).
export type InferenceResponse = paths["/inference"]["post"]["responses"]["200"]["content"]["application/json"];

// ------------------------------------------------------- typed by the schema
// Every call names a path as the API declares it ("/jobs/{id}") and takes
// openapi-fetch's options: ``params.path`` fills the path's ``{name}``s,
// ``params.query`` the query string, ``body`` the JSON body. The types come
// from api-schema.d.ts, so a misspelt path, a missing parameter or a reply
// read wrongly fails `tsc`, not the page.

export type Method = "get" | "put" | "post" | "delete" | "patch";

/** The key prefix of every load of ``path`` (what ``client.useQuery("get", path, ...)`` keys under), for ``invalidates``: tsc refuses a path the API lacks. */
export const key = <P extends PathsWithMethod<paths, "get">>(path: P) => ["get", path] as const;

/** What a call of ``M`` on ``P`` takes, and the reply's body: its JSON, its text with ``parseAs: "text"``, nothing for 204. */
type Init<M extends Method, P extends PathsWithMethod<paths, M>> = MaybeOptionalInit<paths[P], M>;
type Reply<M extends Method, P extends PathsWithMethod<paths, M>, I> =
  paths[P][M] extends infer O extends Record<string, unknown> ? Required<FetchResponse<O, I, MediaType>>["data"] : never;
/** The options, optional when nothing in them is required. */
type InitArgs<I> = RequiredKeysOf<I> extends never ? [init?: I] : [init: I];

type Call<M extends Method> = <P extends PathsWithMethod<paths, M>, I extends Init<M, P>>(path: P, ...init: InitArgs<I>) => Promise<Reply<M, P, I>>;

/** What ``upload`` sends to a POST of ``P``: its path's and query's parameters as ``post`` takes them, and the file. */
export interface Sending<P extends PathsWithMethod<paths, "post">> {
  params: Init<"post", P> extends { params?: infer X } ? X : never;
  file: Blob;
  /** The file's media type, when it is not the Blob's own. */
  contentType?: string;
  /** Told the bytes sent so far and the file's size, as they go up. */
  onProgress?(sent: number, total: number): void;
  signal?: AbortSignal;
}

export interface ApiClient extends OpenapiQueryClient<paths> {
  get: Call<"get">;
  post: Call<"post">;
  put: Call<"put">;
  patch: Call<"patch">;
  delete: Call<"delete">;
  /** The reply itself, unread, for streams and files. Throws AuthError on 401 and ApiError on other failures. */
  raw<M extends Method, P extends PathsWithMethod<paths, M>, I extends Init<M, P>>(method: M, path: P, ...init: InitArgs<I>): Promise<Response>;
  /** The same client, sending ``headers`` too: the playground tags its requests with one. */
  with(headers: Record<string, string>): ApiClient;
  /**
   * A POST whose body is a file, telling how much of it went up as it goes, which fetch cannot: sent with
   * XMLHttpRequest, as uploaders do. Answers the reply's body as ``post`` does, with the same AuthError and ApiError;
   * a stop through ``signal`` rejects with an AbortError.
   */
  upload<P extends PathsWithMethod<paths, "post">>(path: P, sending: Sending<P>): Promise<Reply<"post", P, Init<"post", P>>>;
}

/** FastAPI's "detail": a message, or a list of validation errors. */
function fmtDetail(detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((d: { loc?: (string | number)[]; msg?: string }) => {
        const where = (d.loc ?? []).slice(1).join(".");
        return where ? `${where}: ${d.msg}` : String(d.msg);
      })
      .join("; ");
  }
  return JSON.stringify(detail);
}

/** One path parameter: each "/"-separated part encoded, so a model ID's slash stays a slash (``{model_id:path}``). */
function encodeParam(value: unknown): string {
  return String(value)
    .split("/")
    .map((part) => (part === "." || part === ".." ? part.replace(/\./g, "%2E") : encodeURIComponent(part)))
    .join("/");
}

/** ``template``'s ``{name}``s filled from ``path``; a value left out is a mistake in the page, not a request. */
export function fillPath(template: string, path: Record<string, unknown> = {}): string {
  return template.replace(/\{(\w+)\}/g, (_, name: string) => {
    const value = path[name];
    if (value === undefined || value === null) throw new Error(`${template}: no value for {${name}}`);
    return encodeParam(value);
  });
}

/** A query as the client sends it: unset values left out, an array's values each under its key. */
export const queryString: (query: Record<string, unknown>) => string = createQuerySerializer();

/** A file as an upload's body: the schema says a binary string; the File goes as it is, its bytes streamed by the browser. */
export const fileBody = (file: File) => ({
  body: file as unknown as string,
  bodySerializer: (body: unknown) => body as BodyInit,
  headers: { "Content-Type": file.type || "application/octet-stream" },
});

/** A reply that is a file to save (``Content-Disposition: attachment``), whatever its type. */
function isAttachment(response: Response): boolean {
  return /^\s*attachment\b/i.test(response.headers.get("Content-Disposition") ?? "");
}

/**
 * Sends ``getKey()`` as X-API-Key, and turns a failed reply into an error the
 * pages catch: AuthError on 401 (after ``onUnauthorized``, told whether a key
 * was sent), ApiError with the server's detail otherwise.
 */
function access(getKey: () => string, onUnauthorized: (hadKey: boolean) => void): Middleware {
  return {
    onRequest({ request }) {
      const key = getKey();
      if (key) request.headers.set("X-API-Key", key);
    },
    async onResponse({ request, response }) {
      if (response.status === 401) {
        onUnauthorized(request.headers.has("X-API-Key"));
        throw new AuthError("Not signed in");
      }
      if (!response.ok) {
        let detail: unknown = null;
        try {
          detail = (JSON.parse(await response.text()) as { detail?: unknown }).detail;
        } catch {
          /* not JSON */
        }
        throw new ApiError(detail ? fmtDetail(detail) : `HTTP ${response.status}`, response.status);
      }
      // No route answers with a page: one here came from something in between (a proxy, or the dev server's
      // fallback for a path it does not forward), and would otherwise reach the caller as if it were the reply.
      // A file is the exception: a download (a bucket's file, an evidence artifact) carries the type it was
      // stored with, which may be text/html, and comes as an attachment, which no such fallback is.
      if (!isAttachment(response) && /^text\/html/i.test(response.headers.get("Content-Type") ?? "")) {
        throw new ApiError(`Expected an API reply, got a web page (HTTP ${response.status})`, response.status);
      }
    },
  };
}

/** ``Sending`` of any path, as the client handles it. */
type AnySending = Omit<Sending<never>, "params"> & { params?: unknown };

/** The reply's body read as JSON, or null when it is empty or not JSON. */
function bodyOf(text: string): unknown {
  try {
    return text ? JSON.parse(text) : null;
  } catch {
    return null;
  }
}

/** A file POSTed with XMLHttpRequest, its progress told as it goes up; failures as the access middleware's. */
function sendFile(
  xhr: XMLHttpRequest,
  url: string,
  headers: Record<string, string>,
  sending: Pick<AnySending, "file" | "onProgress" | "signal">,
  onUnauthorized: (hadKey: boolean) => void,
): Promise<unknown> {
  const { file, onProgress, signal } = sending;
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(new DOMException("The upload was stopped", "AbortError"));
    xhr.open("POST", url);
    for (const [name, value] of Object.entries(headers)) xhr.setRequestHeader(name, value);
    xhr.upload.onprogress = (e) => onProgress?.(e.loaded, e.lengthComputable ? e.total : file.size);
    xhr.onload = () => {
      if (xhr.status === 401) {
        onUnauthorized("X-API-Key" in headers);
        return reject(new AuthError("Not signed in"));
      }
      const body = bodyOf(xhr.responseText);
      if (xhr.status < 200 || xhr.status >= 300) {
        const detail = (body as { detail?: unknown } | null)?.detail;
        return reject(new ApiError(detail ? fmtDetail(detail) : `HTTP ${xhr.status}`, xhr.status));
      }
      if (/^text\/html/i.test(xhr.getResponseHeader("Content-Type") ?? "")) {
        return reject(new ApiError(`Expected an API reply, got a web page (HTTP ${xhr.status})`, xhr.status));
      }
      onProgress?.(file.size, file.size);
      resolve(body);
    };
    xhr.onerror = () => reject(new ApiError("The connection was lost before the service answered: it may or may not have arrived", 0));
    xhr.onabort = () => reject(new DOMException("The upload was stopped", "AbortError"));
    signal?.addEventListener("abort", () => xhr.abort(), { once: true });
    xhr.send(file);
  });
}

/**
 * A client of the API: ``get``/``post``/... answer with the reply's body and
 * throw on a failure, and the hooks of openapi-react-query (``useQuery``,
 * ``queryOptions``...) load into the page's TanStack Query cache, keyed by
 * method, path and options. ``fixed`` headers go on every request (the
 * playground tags its traces with one); ``transport`` is for tests (an
 * origin, since outside a page a URL cannot be relative, and a fetch).
 */
export function createClient(
  getKey: () => string,
  onUnauthorized: (hadKey: boolean) => void,
  fixed: Record<string, string> = {},
  transport: { baseUrl?: string; fetch?: (request: Request) => Promise<Response>; xhr?: () => XMLHttpRequest } = {},
): ApiClient {
  const { xhr: makeXhr = () => new XMLHttpRequest(), ...fetching } = transport;
  const client = createFetchClient<paths>({ headers: fixed, pathSerializer: fillPath, ...fetching });
  client.use(access(getKey, onUnauthorized));

  // The access middleware has thrown for every failure, so a reply that comes back is the body asked for.
  const call =
    (method: Method) =>
    async (path: string, init?: object): Promise<unknown> =>
      (await client.request(method, path as never, init as never)).data;
  return {
    ...createQueryHooks(client),
    get: call("get"),
    post: call("post"),
    put: call("put"),
    patch: call("patch"),
    delete: call("delete"),
    raw: async (method: Method, path: string, init?: object) =>
      (await client.request(method, path as never, { ...init, parseAs: "stream" } as never)).response,
    with: (headers: Record<string, string>) => createClient(getKey, onUnauthorized, { ...fixed, ...headers }, transport),
    upload: (path: string, sending: AnySending) => {
      const { path: values, query } = (sending.params ?? {}) as { path?: Record<string, unknown>; query?: Record<string, unknown> };
      const search = queryString(query ?? {});
      const key = getKey();
      const headers = { ...fixed, "Content-Type": sending.contentType || sending.file.type || "application/octet-stream", ...(key ? { "X-API-Key": key } : {}) };
      return sendFile(makeXhr(), `${fetching.baseUrl ?? ""}${fillPath(path, values)}${search ? `?${search}` : ""}`, headers, sending, onUnauthorized);
    },
  } as ApiClient;
}

// --------------------------------------------------------- the page's client
// Each page makes its one client (shared/session.ts, or the setup page's own) and gives it to everything it draws
// through ApiProvider; a part reads it with useApi() rather than being handed it by every part above it.
const ApiContext = createContext<ApiClient | null>(null);

export const ApiProvider = ApiContext.Provider;

/** The page's client: the one its App gives with ApiProvider. */
export function useApi(): ApiClient {
  const client = useContext(ApiContext);
  if (!client) throw new Error("useApi() outside an ApiProvider: the page's App gives the client");
  return client;
}
