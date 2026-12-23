/** 核对请求是否来自已登录用户；网站公开的 anon key 不算登录。 */
export async function isLoggedIn(req: Request): Promise<boolean> {
  const authorization = req.headers.get('Authorization');
  if (!authorization) return false;

  const response = await fetch(`${Deno.env.get('SUPABASE_URL')}/auth/v1/user`, {
    headers: { apikey: Deno.env.get('SUPABASE_ANON_KEY') ?? '', Authorization: authorization },
    signal: AbortSignal.timeout(5000)
  });
  if (response.ok) {
    const user = await response.json();
    return Boolean(user?.id) && !user.is_anonymous;
  }
  await response.body?.cancel();
  if ([401, 403, 404].includes(response.status)) return false;
  throw new Error('登录状态核对失败，请稍后重试');
}
