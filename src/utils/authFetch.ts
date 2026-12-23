import { supabase } from '../supabaseClient'
import i18n from '../i18n'

/** 后端判定未登录或登录已过期。重试没有意义，需要用户重新登录。 */
export class AuthRequiredError extends Error {
  constructor() {
    super(i18n.global.t('common.loginExpired'))
    this.name = 'AuthRequiredError'
  }
}

/** 当前登录用户的鉴权请求头；getSession 会在 Token 临近过期时自动刷新。 */
export const getAuthHeaders = async (): Promise<Record<string, string>> => {
  const { data: { session } } = await supabase.auth.getSession()
  return session ? { Authorization: `Bearer ${session.access_token}` } : {}
}

/** 调用本站 /api/* 时使用：自动带上登录 Token，收到 401 时抛出 AuthRequiredError。 */
export const authFetch = async (url: string, init: RequestInit = {}): Promise<Response> => {
  const headers = new Headers(init.headers)
  for (const [name, value] of Object.entries(await getAuthHeaders())) {
    headers.set(name, value)
  }

  const response = await fetch(url, { ...init, headers })
  if (response.status === 401) throw new AuthRequiredError()
  return response
}
