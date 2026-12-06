import { forwardToAuthProxy } from "../../../src/vercel-adapter.js";

export async function GET(request: Request): Promise<Response> {
  return forwardToAuthProxy(request, "/auth/google/callback");
}

export async function OPTIONS(request: Request): Promise<Response> {
  return forwardToAuthProxy(request, "/auth/google/callback");
}
