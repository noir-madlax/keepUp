import { supabase } from '../supabaseClient'
import i18n from '../i18n'

/** 请求在鉴权阶段就被拒绝，业务没有执行：401 需要重新登录，503 是暂时无法核对登录状态。 */
export class AuthError extends Error {
  constructor(status: 401 | 503) {
    super(i18n.global.t(status === 401 ? 'common.loginExpired' : 'common.loginCheckFailed'))
    this.name = 'AuthError'
  }
}

export const isAuthFailure = (status: number): status is 401 | 503 => status === 401 || status === 503

/** 当前登录用户的鉴权请求头；getSession 会在 Token 临近过期时自动刷新。 */
export const getAuthHeaders = async (): Promise<Record<string, string>> => {
  const { data: { session } } = await supabase.auth.getSession()
  return session ? { Authorization: `Bearer ${session.access_token}` } : {}
}

/** 调用本站 /api/* 时使用：自动带上登录 Token，鉴权未通过时抛出 AuthError。 */
export const authFetch = async (url: string, init: RequestInit = {}): Promise<Response> => {
  const headers = new Headers(init.headers)
  for (const [name, value] of Object.entries(await getAuthHeaders())) {
    headers.set(name, value)
  }

  const response = await fetch(url, { ...init, headers })
  if (isAuthFailure(response.status)) throw new AuthError(response.status)
  return response
}
