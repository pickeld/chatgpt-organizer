import { useQueryClient } from "@tanstack/react-query";
import { AlertCircle, FolderTree, Loader2 } from "lucide-react";
import { type FormEvent, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";

import { MOCK_MODE } from "@/api";
import { useApi } from "@/api/context";
import { errorMessage, isApiError } from "@/api/errors";
import { qk } from "@/api/queries";
import { ThemeToggle } from "@/components/layout/ThemeToggle";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { safeNext } from "@/lib/links";

export default function LoginPage() {
  const api = useApi();
  const qc = useQueryClient();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!username.trim() || !password) {
      setError("Enter your username and password.");
      return;
    }
    setPending(true);
    setError(null);
    try {
      const me = await api.login(username.trim(), password);
      qc.clear();
      qc.setQueryData(qk.me, me);
      navigate(safeNext(params.get("next")), { replace: true });
    } catch (err) {
      if (isApiError(err) && err.status === 401) setError("Wrong username or password.");
      else if (isApiError(err) && err.status === 429) setError("Too many attempts. Wait a minute and try again.");
      else setError(errorMessage(err));
    } finally {
      setPending(false);
    }
  };

  return (
    <div className="relative flex min-h-dvh items-center justify-center bg-gradient-to-b from-muted/60 to-background px-4">
      <div className="absolute right-4 top-4">
        <ThemeToggle />
      </div>
      <div className="w-full max-w-sm space-y-6">
        <div className="flex flex-col items-center gap-3 text-center">
          <div className="flex size-11 items-center justify-center rounded-xl bg-primary text-primary-foreground shadow">
            <FolderTree className="size-5" aria-hidden="true" />
          </div>
          <div>
            <h1 className="text-xl font-semibold tracking-tight">ChatGPT Organizer</h1>
            <p className="text-sm text-muted-foreground">Self-hosted. Your history stays on this server.</p>
          </div>
        </div>
        <Card>
          <CardHeader>
            <CardTitle>Sign in</CardTitle>
            <CardDescription>Use the admin account configured for this server.</CardDescription>
          </CardHeader>
          <CardContent>
            <form className="space-y-4" onSubmit={(e) => void submit(e)} noValidate>
              <div className="space-y-2">
                <Label htmlFor="username">Username</Label>
                <Input
                  id="username"
                  autoComplete="username"
                  autoFocus
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  aria-invalid={Boolean(error) || undefined}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="password">Password</Label>
                <Input
                  id="password"
                  type="password"
                  autoComplete="current-password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  aria-invalid={Boolean(error) || undefined}
                  aria-describedby={error ? "login-error" : undefined}
                />
              </div>
              {error && (
                <p id="login-error" role="alert" className="flex items-center gap-2 text-sm text-destructive">
                  <AlertCircle className="size-4 shrink-0" aria-hidden="true" />
                  {error}
                </p>
              )}
              <Button type="submit" className="w-full" disabled={pending}>
                {pending && <Loader2 className="animate-spin" aria-hidden="true" />}
                Sign in
              </Button>
            </form>
          </CardContent>
        </Card>
        {MOCK_MODE && <p className="text-center text-xs text-muted-foreground">Mock mode: any username and password work (except “wrong”).</p>}
      </div>
    </div>
  );
}
