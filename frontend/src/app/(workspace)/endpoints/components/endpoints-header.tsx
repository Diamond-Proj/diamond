'use client';

export function EndpointsHeader() {
  return (
    <section className="dashboard-card relative overflow-hidden p-5 md:p-6">
      <div className="pointer-events-none absolute -right-10 -top-16 h-40 w-40 rounded-full bg-emerald-400/6 blur-2xl" />
      <div className="pointer-events-none absolute -left-8 -bottom-12 h-36 w-36 rounded-full bg-primary/5 blur-2xl" />

      <div className="relative z-10 flex flex-col items-start justify-between gap-4 sm:flex-row sm:items-end">
        <div>
          <h1 className="text-2xl font-bold text-slate-900 dark:text-slate-100">
            Endpoint Management
          </h1>
        </div>
      </div>
    </section>
  );
}
