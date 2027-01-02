-- GitLab FOSS CE 19.6.2, db/structure.sql:21946–21962, 38468, 42043–42044, 49881.
-- https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/db/structure.sql#L21946-21962
CREATE SEQUENCE public.feature_gates_id_seq;

CREATE TABLE public.feature_gates (
    id bigint DEFAULT nextval('public.feature_gates_id_seq'::regclass) NOT NULL,
    feature_key character varying NOT NULL,
    key character varying NOT NULL,
    value character varying,
    created_at timestamp without time zone NOT NULL,
    updated_at timestamp without time zone NOT NULL,
    CONSTRAINT feature_gates_pkey PRIMARY KEY (id)
);

ALTER SEQUENCE public.feature_gates_id_seq OWNED BY public.feature_gates.id;

CREATE UNIQUE INDEX index_feature_gates_on_feature_key_and_key_and_value
    ON public.feature_gates USING btree (feature_key, key, value);
