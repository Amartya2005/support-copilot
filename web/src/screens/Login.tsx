import { Zap } from "lucide-react";
import { useState } from "react";

import { BrandMark } from "@/components/layout";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { signIn, type Staff } from "@/lib/api";

export function Login({ onSignedIn }: { onSignedIn: (s: Staff) => void }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      onSignedIn(await signIn(email, password));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Sign-in failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex min-h-screen">
      <aside className="hidden w-14 shrink-0 flex-col items-center gap-3 bg-rail py-4 sm:flex" aria-hidden>
        <Zap className="h-5 w-5" strokeWidth={2.25} />
        <div className="h-px w-7 bg-foreground/20" />
        <BrandMark className="h-8 w-8" />
      </aside>
      <main className="flex flex-1 items-center justify-center p-6">
        <div className="w-full max-w-sm">
          <div className="mb-6 flex items-center gap-3">
            <BrandMark className="h-10 w-10 sm:hidden" />
            <div>
              <h1 className="text-3xl font-bold leading-tight tracking-tight">FocusTrigger Automation</h1>
              <p className="label-caps mt-1 text-muted-foreground">Support Copilot console</p>
            </div>
          </div>
          <Card>
            <CardHeader>
              <CardTitle>Sign in</CardTitle>
              <CardDescription>Use your staff account.</CardDescription>
            </CardHeader>
            <CardContent>
              <form onSubmit={submit} className="flex flex-col gap-4">
                <label className="flex flex-col gap-1.5">
                  <span className="label-caps text-muted-foreground">Email</span>
                  <Input type="email" autoComplete="username" value={email} onChange={(e) => setEmail(e.target.value)} required />
                </label>
                <label className="flex flex-col gap-1.5">
                  <span className="label-caps text-muted-foreground">Password</span>
                  <Input type="password" autoComplete="current-password" value={password}
                         onChange={(e) => setPassword(e.target.value)} required />
                </label>
                {error && <p role="alert" className="text-xs text-critical">{error}</p>}
                <Button type="submit" disabled={busy}>{busy ? "Signing in…" : "Sign in"}</Button>
              </form>
            </CardContent>
          </Card>
        </div>
      </main>
    </div>
  );
}
