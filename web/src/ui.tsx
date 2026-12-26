import type { ReactNode } from 'react'

const WORDS: Record<string, [string, string]> = {
  ALLOW: ['Allowed', 'text-teal'], EXECUTED: ['Paid', 'text-teal'], COMPLETED: ['Completed', 'text-teal'],
  BLOCK: ['Blocked', 'text-stop'], BLOCKED: ['Blocked', 'text-stop'], FAILED: ['Failed', 'text-stop'],
  REJECTED: ['Rejected', 'text-stop'], INTERRUPTED: ['Crashed', 'text-stop'],
  ESCALATE: ['Held for a person', 'text-hold'], ESCALATED: ['Held for a person', 'text-hold'],
  WAITING_FOR_APPROVAL: ['Waiting for a person', 'text-hold'], PENDING: ['Pending', 'text-hold'],
  APPROVED: ['Approved', 'text-teal'], RUNNING: ['Running', 'text-quiet'], QUEUED: ['Queued', 'text-quiet'],
}
export function Outcome({ value, className = '' }: { value: string; className?: string }) {
  const [word, color] = WORDS[value] ?? [value, 'text-quiet']
  return <span className={`font-semibold ${color} ${className}`}>{word}</span>
}

export function Page({ title, intro, children, action }: { title: string; intro: string; children: ReactNode; action?: ReactNode }) {
  return (
    <main className="mx-auto max-w-7xl px-5 py-8">
      <div className="mb-7 flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold tracking-tight text-navy">{title}</h1>
          <p className="mt-2 max-w-[68ch] text-quiet">{intro}</p>
        </div>
        {action}
      </div>
      {children}
    </main>
  )
}

export const Problem = ({ children }: { children: ReactNode }) => (
  <p role="alert" className="my-4 border-l-4 border-stop bg-mist px-4 py-3 text-sm text-stop">{children}</p>
)
export const Empty = ({ children }: { children: ReactNode }) => (
  <div className="bg-mist px-6 py-12 text-center text-quiet">{children}</div>
)
export const Raw = ({ value }: { value: unknown }) => (
  <pre className="mt-2 max-h-72 overflow-auto bg-navy p-3 text-xs leading-relaxed whitespace-pre-wrap text-white">
    {JSON.stringify(value, null, 2)}
  </pre>
)
