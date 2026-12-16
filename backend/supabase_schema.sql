-- Supabase PostgreSQL schema for NEXORA AI skin analysis history
CREATE TABLE IF NOT EXISTS public.skin_analyses (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    predicted_condition TEXT NOT NULL,
    confidence INTEGER,
    predictions JSONB NOT NULL DEFAULT '[]'::jsonb,
    description TEXT NOT NULL,
    symptoms JSONB NOT NULL DEFAULT '[]'::jsonb,
    possible_causes JSONB NOT NULL DEFAULT '[]'::jsonb,
    supportive_care JSONB NOT NULL DEFAULT '[]'::jsonb,
    prevention JSONB NOT NULL DEFAULT '[]'::jsonb,
    when_to_see_doctor JSONB NOT NULL DEFAULT '[]'::jsonb,
    emergency_warning_signs JSONB NOT NULL DEFAULT '[]'::jsonb,
    model_version TEXT NOT NULL,
    image_path TEXT,
    analyzed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE public.skin_analyses
    ADD COLUMN IF NOT EXISTS image_path TEXT;

-- Index for fast user-scoped paginated history and dashboard queries
CREATE INDEX IF NOT EXISTS idx_skin_analyses_user_analyzed_at
    ON public.skin_analyses (user_id, analyzed_at DESC);

-- Enable Row Level Security
ALTER TABLE public.skin_analyses ENABLE ROW LEVEL SECURITY;

-- Policy allowing backend API access (ownership is enforced by backend user_id filtering)
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname = 'public'
          AND tablename = 'skin_analyses'
          AND policyname = 'backend_manage_skin_analyses'
    ) THEN
        CREATE POLICY backend_manage_skin_analyses
            ON public.skin_analyses
            FOR ALL
            USING (true)
            WITH CHECK (true);
    END IF;
END $$;
