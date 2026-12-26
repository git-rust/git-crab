-- Limit first-contribution checks to the author's reviews in this project.
CREATE INDEX reviews_project_author ON reviews(project_id,author);
