import { forwardToAuthProxy } from "../../src/vercel-adapter.js";

export async function POST(request: Request): Promise<Response> {
  return forwardToAuthProxy(request, "/auth/exchange");
}

export async function OPTIONS(request: Request): Promise<Response> {
  return forwardToAuthProxy(request, "/auth/exchange");
}
