-- Match GitLab CE's nullable user_preferences.projects_sort for existing and new users.
ALTER TABLE user_preferences ADD COLUMN projects_sort varchar(64);
