-- GitLab FOSS CE 19.6.2, db/structure.sql:21964–21978, 38470, 42046–42047, 49883.
-- https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/db/structure.sql#L21964-21978
CREATE SEQUENCE public.features_id_seq;

CREATE TABLE public.features (
    id bigint DEFAULT nextval('public.features_id_seq'::regclass) NOT NULL,
    key character varying NOT NULL,
    created_at timestamp without time zone NOT NULL,
    updated_at timestamp without time zone NOT NULL,
    CONSTRAINT features_pkey PRIMARY KEY (id)
);

ALTER SEQUENCE public.features_id_seq OWNED BY public.features.id;

CREATE UNIQUE INDEX index_features_on_key ON public.features USING btree (key);
