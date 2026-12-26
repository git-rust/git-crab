use crate::{Api, GitAccount, Postgres, checked, serve};
use serde_json::{Value, json};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    process::{Command, Stdio},
    thread,
    time::Duration,
};

// Verbatim GitLab CE 1d622aee fixtures from spec/fixtures/lib/gitlab/import_export.
const GROUP_LABELS: &str = r##"{"id":2,"title":"A project label","color":"#428bca","project_id":8,"created_at":"2016-07-22T08:55:44.161Z","updated_at":"2016-07-22T08:55:44.161Z","template":false,"description":"","type":"ProjectLabel","priorities":[{"id":1,"project_id":5,"label_id":1,"priority":1,"created_at":"2016-10-18T09:35:43.338Z","updated_at":"2016-10-18T09:35:43.338Z"}]}
"##;
const GROUP_MILESTONES: &str = r##"{"id":1,"title":"Project milestone","project_id":8,"description":"Project-level milestone","due_date":null,"created_at":"2016-06-14T15:02:04.415Z","updated_at":"2016-06-14T15:02:04.415Z","state":"active","iid":1,"group_id":null}
"##;
const GROUP_ISSUES: &str = r##"{"id":1,"title":"Fugiat est minima quae maxime non similique.","assignee_id":null,"project_id":8,"author_id":1,"created_at":"2017-07-07T18:13:01.138Z","updated_at":"2017-08-15T18:37:40.807Z","branch_name":null,"description":"Quam totam fuga numquam in eveniet.","state":"opened","iid":1,"updated_by_id":1,"confidential":false,"due_date":null,"moved_to_id":null,"lock_version":null,"time_estimate":0,"closed_at":null,"last_edited_at":null,"last_edited_by_id":null,"group_milestone_id":null,"milestone":{"id":1,"title":"Project milestone","project_id":8,"description":"Project-level milestone","due_date":null,"created_at":"2016-06-14T15:02:04.415Z","updated_at":"2016-06-14T15:02:04.415Z","state":"active","iid":1,"group_id":null},"label_links":[{"id":11,"label_id":6,"target_id":1,"target_type":"Issue","created_at":"2017-08-15T18:37:40.795Z","updated_at":"2017-08-15T18:37:40.795Z","label":{"id":6,"title":"group label","color":"#A8D695","project_id":null,"created_at":"2017-08-15T18:37:19.698Z","updated_at":"2017-08-15T18:37:19.698Z","template":false,"description":"","group_id":5,"type":"GroupLabel","priorities":[]}},{"id":11,"label_id":2,"target_id":1,"target_type":"Issue","created_at":"2017-08-15T18:37:40.795Z","updated_at":"2017-08-15T18:37:40.795Z","label":{"id":6,"title":"A project label","color":"#A8D695","project_id":null,"created_at":"2017-08-15T18:37:19.698Z","updated_at":"2017-08-15T18:37:19.698Z","template":false,"description":"","group_id":5,"type":"ProjectLabel","priorities":[]}}]}
{"id":2,"title":"Fugiat est minima quae maxime non similique.","assignee_id":null,"project_id":8,"author_id":1,"created_at":"2017-07-07T18:13:01.138Z","updated_at":"2017-08-15T18:37:40.807Z","branch_name":null,"description":"Quam totam fuga numquam in eveniet.","state":"closed","iid":2,"updated_by_id":1,"confidential":false,"due_date":null,"moved_to_id":null,"lock_version":null,"time_estimate":0,"closed_at":null,"last_edited_at":null,"last_edited_by_id":null,"group_milestone_id":null,"milestone":{"id":2,"title":"A group milestone","description":"Group-level milestone","due_date":null,"created_at":"2016-06-14T15:02:04.415Z","updated_at":"2016-06-14T15:02:04.415Z","state":"active","iid":1,"group_id":100},"label_links":[{"id":11,"label_id":2,"target_id":1,"target_type":"Issue","created_at":"2017-08-15T18:37:40.795Z","updated_at":"2017-08-15T18:37:40.795Z","label":{"id":2,"title":"A project label","color":"#A8D695","project_id":null,"created_at":"2017-08-15T18:37:19.698Z","updated_at":"2017-08-15T18:37:19.698Z","template":false,"description":"","group_id":5,"type":"ProjectLabel","priorities":[]}}]}
{"id":3,"title":"Issue with Epic","author_id":1,"project_id":8,"created_at":"2019-12-08T19:41:11.233Z","updated_at":"2019-12-08T19:41:53.194Z","position":0,"branch_name":null,"description":"Donec at nulla vitae sem molestie rutrum ut at sem.","state":"opened","iid":3,"updated_by_id":null,"confidential":false,"due_date":null,"moved_to_id":null,"issue_assignees":[],"notes":[],"milestone":{"id":2,"title":"A group milestone","description":"Group-level milestone","due_date":null,"created_at":"2016-06-14T15:02:04.415Z","updated_at":"2016-06-14T15:02:04.415Z","state":"active","iid":1,"group_id":100},"iteration":{"created_at":"2022-08-15T12:55:42.607Z","updated_at":"2022-08-15T12:56:19.269Z","start_date":"2022-08-15","due_date":"2022-08-21","group_id":260,"iid":5,"description":"iteration description","iterations_cadence":{"title":"iterations cadence"}},"epic_issue":{"id":78,"relative_position":1073740323,"epic":{"id":1,"group_id":5,"author_id":1,"assignee_id":null,"iid":1,"updated_by_id":null,"last_edited_by_id":null,"lock_version":0,"start_date":null,"end_date":null,"last_edited_at":null,"created_at":"2019-12-08T19:37:07.098Z","updated_at":"2019-12-08T19:43:11.568Z","title":"An epic","description":null,"start_date_sourcing_milestone_id":null,"due_date_sourcing_milestone_id":null,"start_date_fixed":null,"due_date_fixed":null,"start_date_is_fixed":null,"due_date_is_fixed":null,"closed_by_id":null,"closed_at":null,"parent_id":null,"relative_position":null,"state_id":"opened","start_date_sourcing_epic_id":null,"due_date_sourcing_epic_id":null,"milestone_id":null}},"resource_iteration_events":[{"user_id":1,"created_at":"2022-08-17T13:04:02.495Z","action":"add","iteration":{"created_at":"2022-08-15T12:55:42.607Z","updated_at":"2022-08-15T12:56:19.269Z","start_date":"2022-08-15","due_date":"2022-08-21","group_id":260,"iid":5,"description":"iteration description","iterations_cadence":{"title":"iterations cadence"}}}]}
"##;
const SAMPLE_ISSUES: &str = r##"{"id":40,"title":"Voluptatem","author_id":22,"project_id":5,"created_at":"2016-06-14T15:02:08.340Z","updated_at":"2016-06-14T15:02:47.967Z","position":0,"branch_name":null,"description":"Aliquam enim illo et possimus.","state":"opened","iid":10,"updated_by_id":null,"confidential":false,"due_date":"2020-08-07","moved_to_id":null,"test_ee_field":"test","issue_assignees":[{"user_id":1,"issue_id":40},{"user_id":15,"issue_id":40},{"user_id":16,"issue_id":40},{"user_id":16,"issue_id":40},{"user_id":6,"issue_id":40}],"award_emoji":[{"id":1,"name":"musical_keyboard","user_id":1,"awardable_type":"Issue","awardable_id":40,"created_at":"2020-01-07T11:55:22.234Z","updated_at":"2020-01-07T11:55:22.234Z"}],"zoom_meetings":[{"id":1,"project_id":5,"issue_id":40,"url":"https://zoom.us/j/123456789","issue_status":1,"created_at":"2016-06-14T15:02:04.418Z","updated_at":"2016-06-14T15:02:04.418Z"}],"milestone":{"id":1,"title":"test milestone","project_id":8,"description":"test milestone","due_date":null,"created_at":"2016-06-14T15:02:04.415Z","updated_at":"2016-06-14T15:02:04.415Z","state":"active","iid":1,"events":[{"id":487,"target_type":"Milestone","target_id":1,"project_id":46,"created_at":"2016-06-14T15:02:04.418Z","updated_at":"2016-06-14T15:02:04.418Z","action":1,"author_id":18}]},"label_links":[{"id":2,"label_id":2,"target_id":40,"target_type":"Issue","created_at":"2016-07-22T08:57:02.840Z","updated_at":"2016-07-22T08:57:02.840Z","label":{"id":2,"title":"test2","color":"#428bca","project_id":8,"created_at":"2016-07-22T08:55:44.161Z","updated_at":"2016-07-22T08:55:44.161Z","template":false,"description":"","type":"ProjectLabel"}},{"id":3,"label_id":3,"target_id":40,"target_type":"Issue","created_at":"2016-07-22T08:57:02.841Z","updated_at":"2016-07-22T08:57:02.841Z","label":{"id":3,"title":"test3","color":"#428bca","group_id":8,"created_at":"2016-07-22T08:55:44.161Z","updated_at":"2016-07-22T08:55:44.161Z","template":false,"description":"","project_id":null,"type":"GroupLabel","priorities":[{"id":1,"project_id":5,"label_id":1,"priority":1,"created_at":"2016-10-18T09:35:43.338Z","updated_at":"2016-10-18T09:35:43.338Z"}]}}],"notes":[{"id":351,"note":"Quo reprehenderit aliquam qui dicta impedit cupiditate eligendi.","note_html":"<p>something else entirely</p>","cached_markdown_version":917504,"noteable_type":"Issue","author_id":26,"created_at":"2016-06-14T15:02:47.770Z","updated_at":"2016-06-14T15:02:47.770Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":40,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 4"},"events":[],"award_emoji":[{"id":1,"name":"clapper","user_id":1,"awardable_type":"Note","awardable_id":351,"created_at":"2020-01-07T11:55:22.234Z","updated_at":"2020-01-07T11:55:22.234Z"}]},{"id":352,"note":"Est reprehenderit quas aut aspernatur autem recusandae voluptatem.","noteable_type":"Issue","author_id":25,"created_at":"2016-06-14T15:02:47.795Z","updated_at":"2016-06-14T15:02:47.795Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":40,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 3"},"events":[]},{"id":353,"note":"Perspiciatis suscipit voluptates in eius nihil.","noteable_type":"Issue","author_id":22,"created_at":"2016-06-14T15:02:47.823Z","updated_at":"2016-06-14T15:02:47.823Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":40,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 0"},"events":[]},{"id":354,"note":"Aut vel voluptas corrupti nisi provident laboriosam magnam aut.","noteable_type":"Issue","author_id":20,"created_at":"2016-06-14T15:02:47.850Z","updated_at":"2016-06-14T15:02:47.850Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":40,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ottis Schuster II"},"events":[]},{"id":355,"note":"Officia dolore consequatur in saepe cum magni.","noteable_type":"Issue","author_id":16,"created_at":"2016-06-14T15:02:47.876Z","updated_at":"2016-06-14T15:02:47.876Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":40,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Rhett Emmerich IV"},"events":[]},{"id":356,"note":"Cum ipsum rem voluptas eaque et ea.","noteable_type":"Issue","author_id":15,"created_at":"2016-06-14T15:02:47.908Z","updated_at":"2016-06-14T15:02:47.908Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":40,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Burdette Bernier"},"events":[]},{"id":357,"note":"Recusandae excepturi asperiores suscipit autem nostrum.","noteable_type":"Issue","author_id":6,"created_at":"2016-06-14T15:02:47.937Z","updated_at":"2016-06-14T15:02:47.937Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":40,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ari Wintheiser"},"events":[]},{"id":358,"note":"Et hic est id similique et non nesciunt voluptate.","noteable_type":"Issue","author_id":1,"created_at":"2016-06-14T15:02:47.965Z","updated_at":"2016-06-14T15:02:47.965Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":40,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Administrator"},"events":[]}],"resource_label_events":[{"id":244,"action":"remove","issue_id":40,"merge_request_id":null,"label_id":2,"user_id":1,"created_at":"2018-08-28T08:24:00.494Z","label":{"id":2,"title":"test2","color":"#428bca","project_id":8,"created_at":"2016-07-22T08:55:44.161Z","updated_at":"2016-07-22T08:55:44.161Z","template":false,"description":"","type":"ProjectLabel"}}],"sentry_issue":{"id":1,"issue_id":40,"sentry_issue_identifier":1234567891}}
{"id":39,"title":"Issue without assignees","author_id":22,"project_id":5,"created_at":"2016-06-14T15:02:08.233Z","updated_at":"2016-06-14T15:02:48.194Z","position":0,"branch_name":null,"description":"Voluptate vel reprehenderit facilis omnis voluptas magnam tenetur.","state":"opened","iid":9,"updated_by_id":null,"confidential":false,"due_date":"2020-08-14","moved_to_id":null,"issue_assignees":[],"milestone":{"id":1,"title":"test milestone","project_id":8,"description":"test milestone","due_date":null,"created_at":"2016-06-14T15:02:04.415Z","updated_at":"2016-06-14T15:02:04.415Z","state":"active","iid":1,"events":[{"id":487,"target_type":"Milestone","target_id":1,"project_id":46,"created_at":"2016-06-14T15:02:04.418Z","updated_at":"2016-06-14T15:02:04.418Z","action":1,"author_id":18}]},"notes":[{"id":359,"note":"Quo eius velit quia et id quam.","noteable_type":"Issue","author_id":26,"created_at":"2016-06-14T15:02:48.009Z","updated_at":"2016-06-14T15:02:48.009Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":39,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 4"},"events":[]},{"id":360,"note":"Nulla commodi ratione cumque id autem.","noteable_type":"Issue","author_id":25,"created_at":"2016-06-14T15:02:48.032Z","updated_at":"2016-06-14T15:02:48.032Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":39,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 3"},"events":[]},{"id":361,"note":"Illum non ea sed dolores corrupti.","noteable_type":"Issue","author_id":22,"created_at":"2016-06-14T15:02:48.056Z","updated_at":"2016-06-14T15:02:48.056Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":39,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 0"},"events":[]},{"id":362,"note":"Facere dolores ipsum dolorum maiores omnis occaecati ab.","noteable_type":"Issue","author_id":20,"created_at":"2016-06-14T15:02:48.082Z","updated_at":"2016-06-14T15:02:48.082Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":39,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ottis Schuster II"},"events":[]},{"id":363,"note":"Quod laudantium similique sint aut est ducimus.","noteable_type":"Issue","author_id":16,"created_at":"2016-06-14T15:02:48.113Z","updated_at":"2016-06-14T15:02:48.113Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":39,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Rhett Emmerich IV"},"events":[]},{"id":364,"note":"Aut omnis eos esse incidunt vero reiciendis.","noteable_type":"Issue","author_id":15,"created_at":"2016-06-14T15:02:48.139Z","updated_at":"2016-06-14T15:02:48.139Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":39,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Burdette Bernier"},"events":[]},{"id":365,"note":"Beatae dolore et doloremque asperiores sunt.","noteable_type":"Issue","author_id":6,"created_at":"2016-06-14T15:02:48.162Z","updated_at":"2016-06-14T15:02:48.162Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":39,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ari Wintheiser"},"events":[]},{"id":366,"note":"Doloribus ipsam ex delectus rerum libero recusandae modi repellendus.","noteable_type":"Issue","author_id":1,"created_at":"2016-06-14T15:02:48.192Z","updated_at":"2016-06-14T15:02:48.192Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":39,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Administrator"},"events":[]}]}
{"id":38,"title":"Quasi adipisci non cupiditate dolorem quo qui earum sed.","author_id":6,"project_id":5,"created_at":"2016-06-14T15:02:08.154Z","updated_at":"2016-06-14T15:02:48.614Z","position":0,"branch_name":null,"description":"Ea recusandae neque autem tempora.","state":"closed","iid":8,"updated_by_id":null,"confidential":false,"due_date":"2020-08-21","moved_to_id":null,"label_links":[{"id":99,"label_id":2,"target_id":38,"target_type":"Issue","created_at":"2016-07-22T08:57:02.840Z","updated_at":"2016-07-22T08:57:02.840Z","label":{"id":2,"title":"test2","color":"#428bca","project_id":8,"created_at":"2016-07-22T08:55:44.161Z","updated_at":"2016-07-22T08:55:44.161Z","template":false,"description":"","type":"ProjectLabel"}}],"notes":[{"id":367,"note":"Accusantium fugiat et eaque quisquam esse corporis.","noteable_type":"Issue","author_id":26,"created_at":"2016-06-14T15:02:48.235Z","updated_at":"2016-06-14T15:02:48.235Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":38,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 4"},"events":[]},{"id":368,"note":"Ea labore eum nam qui laboriosam.","noteable_type":"Issue","author_id":25,"created_at":"2016-06-14T15:02:48.261Z","updated_at":"2016-06-14T15:02:48.261Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":38,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 3"},"events":[]},{"id":369,"note":"Accusantium quis sed molestiae et.","noteable_type":"Issue","author_id":22,"created_at":"2016-06-14T15:02:48.294Z","updated_at":"2016-06-14T15:02:48.294Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":38,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 0"},"events":[]},{"id":370,"note":"Corporis numquam a voluptatem pariatur asperiores dolorem delectus autem.","noteable_type":"Issue","author_id":20,"created_at":"2016-06-14T15:02:48.523Z","updated_at":"2016-06-14T15:02:48.523Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":38,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ottis Schuster II"},"events":[]},{"id":371,"note":"Ea accusantium maxime voluptas rerum.","noteable_type":"Issue","author_id":16,"created_at":"2016-06-14T15:02:48.546Z","updated_at":"2016-06-14T15:02:48.546Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":38,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Rhett Emmerich IV"},"events":[]},{"id":372,"note":"Pariatur iusto et et excepturi similique ipsam eum.","noteable_type":"Issue","author_id":15,"created_at":"2016-06-14T15:02:48.569Z","updated_at":"2016-06-14T15:02:48.569Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":38,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Burdette Bernier"},"events":[]},{"id":373,"note":"Aliquam et culpa officia iste eius.","noteable_type":"Issue","author_id":6,"created_at":"2016-06-14T15:02:48.591Z","updated_at":"2016-06-14T15:02:48.591Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":38,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ari Wintheiser"},"events":[]},{"id":374,"note":"Ab id velit id unde laborum.","noteable_type":"Issue","author_id":1,"created_at":"2016-06-14T15:02:48.613Z","updated_at":"2016-06-14T15:02:48.613Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":38,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Administrator"},"events":[]}]}
{"id":37,"title":"Cupiditate quo aut ducimus minima molestiae vero numquam possimus.","author_id":20,"project_id":5,"created_at":"2016-06-14T15:02:08.051Z","updated_at":"2016-06-14T15:02:48.854Z","position":0,"branch_name":null,"description":"Maiores architecto quos in dolorem.","state":"opened","iid":7,"updated_by_id":null,"confidential":false,"due_date":null,"moved_to_id":null,"notes":[{"id":375,"note":"Quasi fugit qui sed eligendi aut quia.","noteable_type":"Issue","author_id":26,"created_at":"2016-06-14T15:02:48.647Z","updated_at":"2016-06-14T15:02:48.647Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":37,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 4"},"events":[]},{"id":376,"note":"Esse nesciunt voluptatem ex vero est consequatur.","noteable_type":"Issue","author_id":25,"created_at":"2016-06-14T15:02:48.674Z","updated_at":"2016-06-14T15:02:48.674Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":37,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 3"},"events":[]},{"id":377,"note":"Similique qui quas non aut et velit sequi in.","noteable_type":"Issue","author_id":22,"created_at":"2016-06-14T15:02:48.696Z","updated_at":"2016-06-14T15:02:48.696Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":37,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 0"},"events":[]},{"id":378,"note":"Eveniet ut cupiditate repellendus numquam in esse eius.","noteable_type":"Issue","author_id":20,"created_at":"2016-06-14T15:02:48.720Z","updated_at":"2016-06-14T15:02:48.720Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":37,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ottis Schuster II"},"events":[]},{"id":379,"note":"Velit est dolorem adipisci rerum sed iure.","noteable_type":"Issue","author_id":16,"created_at":"2016-06-14T15:02:48.755Z","updated_at":"2016-06-14T15:02:48.755Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":37,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Rhett Emmerich IV"},"events":[]},{"id":380,"note":"Voluptatem ullam ab ut illo ut quo.","noteable_type":"Issue","author_id":15,"created_at":"2016-06-14T15:02:48.793Z","updated_at":"2016-06-14T15:02:48.793Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":37,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Burdette Bernier"},"events":[]},{"id":381,"note":"Voluptatem impedit beatae quasi ipsa earum consectetur.","noteable_type":"Issue","author_id":6,"created_at":"2016-06-14T15:02:48.823Z","updated_at":"2016-06-14T15:02:48.823Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":37,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ari Wintheiser"},"events":[]},{"id":382,"note":"Nihil officiis eaque incidunt sunt voluptatum excepturi.","noteable_type":"Issue","author_id":1,"created_at":"2016-06-14T15:02:48.852Z","updated_at":"2016-06-14T15:02:48.852Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":37,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Administrator"},"events":[]}]}
{"id":36,"title":"Necessitatibus dolor est enim quia rem suscipit quidem voluptas ullam.","author_id":16,"project_id":5,"created_at":"2016-06-14T15:02:07.958Z","updated_at":"2016-06-14T15:02:49.044Z","position":0,"branch_name":null,"description":"Ut aut ut et tenetur velit aut id modi.","state":"opened","iid":6,"updated_by_id":null,"confidential":false,"due_date":null,"moved_to_id":null,"notes":[{"id":383,"note":"Excepturi deleniti sunt rerum nesciunt vero fugiat possimus.","noteable_type":"Issue","author_id":26,"created_at":"2016-06-14T15:02:48.885Z","updated_at":"2016-06-14T15:02:48.885Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":36,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 4"},"events":[]},{"id":384,"note":"Et est nemo sed nam sed.","noteable_type":"Issue","author_id":25,"created_at":"2016-06-14T15:02:48.910Z","updated_at":"2016-06-14T15:02:48.910Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":36,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 3"},"events":[]},{"id":385,"note":"Animi mollitia nulla facere amet aut quaerat.","noteable_type":"Issue","author_id":22,"created_at":"2016-06-14T15:02:48.934Z","updated_at":"2016-06-14T15:02:48.934Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":36,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 0"},"events":[]},{"id":386,"note":"Excepturi id voluptas ut odio officiis omnis.","noteable_type":"Issue","author_id":20,"created_at":"2016-06-14T15:02:48.955Z","updated_at":"2016-06-14T15:02:48.955Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":36,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ottis Schuster II"},"events":[]},{"id":387,"note":"Molestiae labore officiis magni et eligendi quasi maxime.","noteable_type":"Issue","author_id":16,"created_at":"2016-06-14T15:02:48.978Z","updated_at":"2016-06-14T15:02:48.978Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":36,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Rhett Emmerich IV"},"events":[]},{"id":388,"note":"Officia tenetur praesentium rem nam non.","noteable_type":"Issue","author_id":15,"created_at":"2016-06-14T15:02:49.001Z","updated_at":"2016-06-14T15:02:49.001Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":36,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Burdette Bernier"},"events":[]},{"id":389,"note":"Et et et molestiae reprehenderit.","noteable_type":"Issue","author_id":6,"created_at":"2016-06-14T15:02:49.022Z","updated_at":"2016-06-14T15:02:49.022Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":36,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ari Wintheiser"},"events":[]},{"id":390,"note":"Aperiam in consequatur est sunt cum quia.","noteable_type":"Issue","author_id":1,"created_at":"2016-06-14T15:02:49.043Z","updated_at":"2016-06-14T15:02:49.043Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":36,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Administrator"},"events":[]}]}
{"id":35,"title":"Repellat praesentium deserunt maxime incidunt harum porro qui.","author_id":20,"project_id":5,"created_at":"2016-06-14T15:02:07.832Z","updated_at":"2016-06-14T15:02:49.226Z","position":0,"branch_name":null,"description":"Dicta nisi nihil non ipsa velit.","state":"closed","iid":5,"updated_by_id":null,"confidential":false,"due_date":null,"moved_to_id":null,"notes":[{"id":391,"note":"Qui magnam et assumenda quod id dicta necessitatibus.","noteable_type":"Issue","author_id":26,"created_at":"2016-06-14T15:02:49.075Z","updated_at":"2016-06-14T15:02:49.075Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":35,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 4"},"events":[]},{"id":392,"note":"Consectetur deserunt possimus dolor est odio.","noteable_type":"Issue","author_id":25,"created_at":"2016-06-14T15:02:49.095Z","updated_at":"2016-06-14T15:02:49.095Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":35,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 3"},"events":[]},{"id":393,"note":"Labore nisi quo cumque voluptas consequatur aut qui.","noteable_type":"Issue","author_id":22,"created_at":"2016-06-14T15:02:49.117Z","updated_at":"2016-06-14T15:02:49.117Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":35,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 0"},"events":[]},{"id":394,"note":"Et totam facilis voluptas et enim.","noteable_type":"Issue","author_id":20,"created_at":"2016-06-14T15:02:49.138Z","updated_at":"2016-06-14T15:02:49.138Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":35,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ottis Schuster II"},"events":[]},{"id":395,"note":"Ratione sint pariatur sed omnis eligendi quo libero exercitationem.","noteable_type":"Issue","author_id":16,"created_at":"2016-06-14T15:02:49.160Z","updated_at":"2016-06-14T15:02:49.160Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":35,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Rhett Emmerich IV"},"events":[]},{"id":396,"note":"Iure hic autem id voluptatem.","noteable_type":"Issue","author_id":15,"created_at":"2016-06-14T15:02:49.182Z","updated_at":"2016-06-14T15:02:49.182Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":35,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Burdette Bernier"},"events":[]},{"id":397,"note":"Excepturi eum laboriosam delectus repellendus odio nisi et voluptatem.","noteable_type":"Issue","author_id":6,"created_at":"2016-06-14T15:02:49.205Z","updated_at":"2016-06-14T15:02:49.205Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":35,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ari Wintheiser"},"events":[]},{"id":398,"note":"Ut quis ex soluta consequatur et blanditiis.","noteable_type":"Issue","author_id":1,"created_at":"2016-06-14T15:02:49.225Z","updated_at":"2016-06-14T15:02:49.225Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":35,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Administrator"},"events":[]}]}
{"id":34,"title":"Ullam expedita deserunt libero consequatur quia dolor harum perferendis facere quidem.","author_id":1,"project_id":5,"created_at":"2016-06-14T15:02:07.717Z","updated_at":"2016-06-14T15:02:49.416Z","position":0,"branch_name":null,"description":"Ut et explicabo vel voluptatem consequuntur ut sed.","state":"closed","iid":4,"updated_by_id":null,"confidential":false,"due_date":null,"moved_to_id":null,"notes":[{"id":399,"note":"Dolor iste tempora tenetur non vitae maiores voluptatibus.","noteable_type":"Issue","author_id":26,"created_at":"2016-06-14T15:02:49.256Z","updated_at":"2016-06-14T15:02:49.256Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":34,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 4"},"events":[]},{"id":400,"note":"Aut sit quidem qui adipisci maxime excepturi iusto.","noteable_type":"Issue","author_id":25,"created_at":"2016-06-14T15:02:49.284Z","updated_at":"2016-06-14T15:02:49.284Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":34,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 3"},"events":[]},{"id":401,"note":"Et a necessitatibus autem quidem animi sunt voluptatum rerum.","noteable_type":"Issue","author_id":22,"created_at":"2016-06-14T15:02:49.305Z","updated_at":"2016-06-14T15:02:49.305Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":34,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 0"},"events":[]},{"id":402,"note":"Esse laboriosam quo voluptatem quis molestiae.","noteable_type":"Issue","author_id":20,"created_at":"2016-06-14T15:02:49.328Z","updated_at":"2016-06-14T15:02:49.328Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":34,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ottis Schuster II"},"events":[]},{"id":403,"note":"Nemo magnam distinctio est ut voluptate ea.","noteable_type":"Issue","author_id":16,"created_at":"2016-06-14T15:02:49.350Z","updated_at":"2016-06-14T15:02:49.350Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":34,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Rhett Emmerich IV"},"events":[]},{"id":404,"note":"Omnis sed rerum neque rerum quae quam nulla officiis.","noteable_type":"Issue","author_id":15,"created_at":"2016-06-14T15:02:49.372Z","updated_at":"2016-06-14T15:02:49.372Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":34,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Burdette Bernier"},"events":[]},{"id":405,"note":"Quo soluta dolorem vitae ad consequatur qui aut dicta.","noteable_type":"Issue","author_id":6,"created_at":"2016-06-14T15:02:49.394Z","updated_at":"2016-06-14T15:02:49.394Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":34,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ari Wintheiser"},"events":[]},{"id":406,"note":"Magni minus est aut aut totam ut.","noteable_type":"Issue","author_id":1,"created_at":"2016-06-14T15:02:49.414Z","updated_at":"2016-06-14T15:02:49.414Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":34,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Administrator"},"events":[]}]}
{"id":33,"title":"Numquam accusamus eos iste exercitationem magni non inventore.","author_id":26,"project_id":5,"created_at":"2016-06-14T15:02:07.611Z","updated_at":"2016-06-14T15:02:49.661Z","position":0,"branch_name":null,"description":"Non asperiores velit accusantium voluptate.","state":"closed","iid":3,"updated_by_id":null,"confidential":false,"due_date":null,"moved_to_id":null,"notes":[{"id":407,"note":"Quod ea et possimus architecto.","noteable_type":"Issue","author_id":26,"created_at":"2016-06-14T15:02:49.450Z","updated_at":"2016-06-14T15:02:49.450Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":33,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 4"},"events":[]},{"id":408,"note":"Reiciendis est et unde perferendis dicta ut praesentium quasi.","noteable_type":"Issue","author_id":25,"created_at":"2016-06-14T15:02:49.503Z","updated_at":"2016-06-14T15:02:49.503Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":33,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 3"},"events":[]},{"id":409,"note":"Magni quia odio blanditiis pariatur voluptas.","noteable_type":"Issue","author_id":22,"created_at":"2016-06-14T15:02:49.527Z","updated_at":"2016-06-14T15:02:49.527Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":33,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 0"},"events":[]},{"id":410,"note":"Enim quam ut et et et.","noteable_type":"Issue","author_id":20,"created_at":"2016-06-14T15:02:49.551Z","updated_at":"2016-06-14T15:02:49.551Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":33,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ottis Schuster II"},"events":[]},{"id":411,"note":"Fugit voluptatem ratione maxime expedita.","noteable_type":"Issue","author_id":16,"created_at":"2016-06-14T15:02:49.578Z","updated_at":"2016-06-14T15:02:49.578Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":33,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Rhett Emmerich IV"},"events":[]},{"id":412,"note":"Voluptatem enim aut ipsa et et ducimus.","noteable_type":"Issue","author_id":15,"created_at":"2016-06-14T15:02:49.604Z","updated_at":"2016-06-14T15:02:49.604Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":33,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Burdette Bernier"},"events":[]},{"id":413,"note":"Quia repellat fugiat consectetur quidem.","noteable_type":"Issue","author_id":6,"created_at":"2016-06-14T15:02:49.631Z","updated_at":"2016-06-14T15:02:49.631Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":33,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ari Wintheiser"},"events":[]},{"id":414,"note":"Corporis ipsum et ea necessitatibus quod assumenda repudiandae quam.","noteable_type":"Issue","author_id":1,"created_at":"2016-06-14T15:02:49.659Z","updated_at":"2016-06-14T15:02:49.659Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":33,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Administrator"},"events":[]}]}
{"id":32,"title":"Necessitatibus magnam qui at velit consequatur perspiciatis.","author_id":15,"project_id":5,"created_at":"2016-06-14T15:02:07.431Z","updated_at":"2016-06-14T15:02:49.884Z","position":0,"branch_name":null,"description":"Molestiae corporis magnam et fugit aliquid nulla quia.","state":"closed","iid":2,"updated_by_id":null,"confidential":false,"due_date":null,"moved_to_id":null,"notes":[{"id":415,"note":"Nemo consequatur sed blanditiis qui id iure dolores.","noteable_type":"Issue","author_id":26,"created_at":"2016-06-14T15:02:49.694Z","updated_at":"2016-06-14T15:02:49.694Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":32,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 4"},"events":[]},{"id":416,"note":"Voluptas ab accusantium dicta in.","noteable_type":"Issue","author_id":25,"created_at":"2016-06-14T15:02:49.718Z","updated_at":"2016-06-14T15:02:49.718Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":32,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 3"},"events":[]},{"id":417,"note":"Esse odit qui a et eum ducimus.","noteable_type":"Issue","author_id":22,"created_at":"2016-06-14T15:02:49.741Z","updated_at":"2016-06-14T15:02:49.741Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":32,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 0"},"events":[]},{"id":418,"note":"Sequi dolor doloribus ratione placeat repellendus.","noteable_type":"Issue","author_id":20,"created_at":"2016-06-14T15:02:49.767Z","updated_at":"2016-06-14T15:02:49.767Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":32,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ottis Schuster II"},"events":[]},{"id":419,"note":"Quae aspernatur rem est similique.","noteable_type":"Issue","author_id":16,"created_at":"2016-06-14T15:02:49.796Z","updated_at":"2016-06-14T15:02:49.796Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":32,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Rhett Emmerich IV"},"events":[]},{"id":420,"note":"Voluptate omnis et id rerum non nesciunt laudantium assumenda.","noteable_type":"Issue","author_id":15,"created_at":"2016-06-14T15:02:49.825Z","updated_at":"2016-06-14T15:02:49.825Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":32,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Burdette Bernier"},"events":[]},{"id":421,"note":"Quia enim ab et eligendi.","noteable_type":"Issue","author_id":6,"created_at":"2016-06-14T15:02:49.853Z","updated_at":"2016-06-14T15:02:49.853Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":32,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ari Wintheiser"},"events":[]},{"id":422,"note":"In fugiat rerum voluptas quas officia.","noteable_type":"Issue","author_id":1,"created_at":"2016-06-14T15:02:49.881Z","updated_at":"2016-06-14T15:02:49.881Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":32,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Administrator"},"events":[]}]}
{"id":31,"title":"issue_with_timelogs","author_id":16,"project_id":5,"created_at":"2016-06-14T15:02:07.280Z","updated_at":"2016-06-14T15:02:50.134Z","position":0,"branch_name":null,"description":"Quod ad architecto qui est sed quia.","state":"closed","iid":1,"updated_by_id":null,"confidential":false,"due_date":null,"moved_to_id":null,"timelogs":[{"id":1,"time_spent":72000,"user_id":1,"created_at":"2019-12-27T09:15:22.302Z","updated_at":"2019-12-27T09:15:22.302Z","spent_at":"2019-12-27T00:00:00.000Z"}],"notes":[{"id":423,"note":"A mollitia qui iste consequatur eaque iure omnis sunt.","noteable_type":"Issue","author_id":26,"created_at":"2016-06-14T15:02:49.933Z","updated_at":"2016-06-14T15:02:49.933Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":31,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 4"},"events":[]},{"id":424,"note":"Eveniet est et blanditiis sequi alias.","noteable_type":"Issue","author_id":25,"created_at":"2016-06-14T15:02:49.965Z","updated_at":"2016-06-14T15:02:49.965Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":31,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 3"},"events":[]},{"id":425,"note":"Commodi tempore voluptas doloremque est.","noteable_type":"Issue","author_id":22,"created_at":"2016-06-14T15:02:49.996Z","updated_at":"2016-06-14T15:02:49.996Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":31,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"User 0"},"events":[]},{"id":426,"note":"Quo libero impedit odio debitis rerum aspernatur.","noteable_type":"Issue","author_id":20,"created_at":"2016-06-14T15:02:50.024Z","updated_at":"2016-06-14T15:02:50.024Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":31,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ottis Schuster II"},"events":[]},{"id":427,"note":"Dolorem voluptatem qui labore deserunt.","noteable_type":"Issue","author_id":16,"created_at":"2016-06-14T15:02:50.049Z","updated_at":"2016-06-14T15:02:50.049Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":31,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Rhett Emmerich IV"},"events":[]},{"id":428,"note":"Est blanditiis laboriosam enim ipsam.","noteable_type":"Issue","author_id":15,"created_at":"2016-06-14T15:02:50.077Z","updated_at":"2016-06-14T15:02:50.077Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":31,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Burdette Bernier"},"events":[]},{"id":429,"note":"Et in voluptatem animi dolorem eos.","noteable_type":"Issue","author_id":6,"created_at":"2016-06-14T15:02:50.107Z","updated_at":"2016-06-14T15:02:50.107Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":31,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Ari Wintheiser"},"events":[]},{"id":430,"note":"Unde culpa voluptate qui sint quos.","noteable_type":"Issue","author_id":1,"created_at":"2016-06-14T15:02:50.132Z","updated_at":"2016-06-14T15:02:50.132Z","project_id":5,"attachment":{"url":null},"line_code":null,"commit_id":null,"noteable_id":31,"system":false,"st_diff":null,"updated_by_id":null,"author":{"name":"Administrator"},"events":[]}]}
"##;

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn imports_issues_with_preserved_numbering_and_restored_history() {
    let temp = tempfile::Builder::new()
        .prefix("forge-import-issues-")
        .tempdir()
        .unwrap();
    let root = temp.path();
    let normal = root.join("source");
    fs::create_dir(&normal).unwrap();
    let restored = root.join("restored");
    fs::create_dir(&restored).unwrap();
    let identities = root.join("users.tsv");
    fs::write(&identities, "1\talice\n20\tbob\n").unwrap();
    let path = root.join("issues.ndjson");
    let postgres = Postgres::start(&normal);
    let alice_token = String::from_utf8(checked(postgres.forge().args(["create-user", "alice"])))
        .unwrap()
        .trim()
        .to_owned();
    checked(postgres.forge().args(["create-user", "bob"]));
    let other_token = String::from_utf8(checked(postgres.forge().args(["create-user", "other"])))
        .unwrap()
        .trim()
        .to_owned();
    let (app, base) = serve(postgres.forge(), &normal);
    let alice = GitAccount::with_token(&normal, &base, "alice", &alice_token);
    let other = GitAccount::with_token(&normal, &base, "other", &other_token);
    let api = Api::new(&base, &alice);
    let project = api.post(
        "/api/v4/projects",
        json!({"name": "history", "initialize_with_readme": true}),
    );
    let scope = format!("/api/v4/projects/{}", project["id"].as_i64().unwrap());
    api.expect(
        "PUT",
        "/api/projects/alice/history/members/bob",
        Some(json!({"role": "reader"})),
        204,
    );
    let time0 = "2020-01-02T03:04:05Z";
    let merge = |base: &Value, extra: Value| -> Value {
        let mut value = base.clone();
        let Value::Object(map) = &mut value else {
            unreachable!("expected an object")
        };
        if let Value::Object(fields) = extra {
            for (key, value) in fields {
                map.insert(key, value);
            }
        }
        value
    };
    let row = |id: i64, iid: i64, changes: Value| -> Value {
        merge(
            &json!({
                "id": id,
                "iid": iid,
                "project_id": 8,
                "author_id": 1,
                "title": format!("issue-{iid}"),
                "description": "text",
                "confidential": false,
                "state": "opened",
                "created_at": time0,
                "updated_at": time0,
            }),
            changes,
        )
    };
    let note = json!({
        "id": 71,
        "project_id": 8,
        "noteable_type": "Issue",
        "noteable_id": 70,
        "note": "<ordinary text>",
        "note_html": "<em>cache</em>",
        "system": false,
        "author_id": 20,
        "created_at": time0,
        "updated_at": time0,
    });
    let ticket = row(
        70,
        18,
        json!({
            "assignee_id": 20,
            "start_date": "2027-01-10",
            "due_date": "2027-01-15",
            "milestone": {"id": 55, "project_id": 8},
            "label_links": [{"target_type": "Issue", "target_id": 70, "label": {"id": 17, "project_id": 8}}],
            "notes": [
                note.clone(),
                merge(&note, json!({"id": 72, "note": "Internal fixture", "internal": true})),
                merge(&note, json!({"id": 73, "system": true})),
                merge(&note, json!({"id": 74, "note": "Legacy internal fixture", "confidential": true})),
                merge(&note, json!({"id": 75, "noteable_id": 888})),
                merge(&note, json!({"id": 76, "project_id": 9})),
            ],
        }),
    );
    let closed = row(
        77,
        21,
        json!({"state": "closed", "closed_at": time0, "closed_by_id": 20}),
    );
    let restricted = json!({"iid": 40, "project_id": 8, "confidential": true});
    let locked =
        json!({"iid": 39, "project_id": 8, "confidential": false, "discussion_locked": true});
    let foreign = json!({"project_id": 10});
    let records = vec![
        ticket.clone(),
        closed.clone(),
        restricted.clone(),
        foreign.clone(),
        locked.clone(),
    ];
    let write_rows = |rows: &[Value]| {
        fs::write(
            &path,
            rows.iter()
                .map(|row| format!("{row}\n"))
                .collect::<String>(),
        )
        .unwrap();
    };
    let import = |db: &Postgres| {
        let mut command = db.forge();
        command.args([
            "import-issues",
            "--owner",
            "alice",
            "--name",
            "history",
            "--source-project",
            "8",
            "--source",
        ]);
        command.arg(&path).args(["--users"]).arg(&identities);
        command
    };
    let fails = |needle: &str| {
        let result = import(&postgres).output().unwrap();
        assert!(!result.status.success(), "import unexpectedly succeeded");
        let stderr = String::from_utf8_lossy(&result.stderr);
        assert!(
            stderr.contains(needle),
            "missing {needle:?} in stderr: {stderr}"
        );
    };
    let runs = |needle: &str| {
        let result = import(&postgres).output().unwrap();
        assert!(result.status.success());
        let stdout = String::from_utf8_lossy(&result.stdout).to_string();
        assert!(
            stdout.contains(needle),
            "missing {needle:?} in stdout: {stdout}"
        );
        stdout
    };
    let iids = || {
        let mut iids: Vec<i64> = api
            .get(&format!("{scope}/issues"))
            .as_array()
            .unwrap()
            .iter()
            .map(|issue| issue["iid"].as_i64().unwrap())
            .collect();
        iids.sort_unstable();
        iids
    };
    // Replay the original --upstream-dir scenario on the pinned CE exports.
    let into =
        |kind: &str, name: &str, source_project: &str, file: &std::path::Path, users: bool| {
            let mut command = postgres.forge();
            command.arg(kind).args([
                "--owner",
                "alice",
                "--name",
                name,
                "--source-project",
                source_project,
                "--source",
            ]);
            command.arg(file);
            if users {
                command.args(["--users"]).arg(&identities);
            }
            command
        };
    let write_ndjson = |file: &std::path::Path, rows: &[Value]| {
        fs::write(
            file,
            rows.iter()
                .map(|row| format!("{row}\n"))
                .collect::<String>(),
        )
        .unwrap();
    };
    let real = api.post("/api/v4/projects", json!({"name": "real"}));
    let real_scope = format!("/api/v4/projects/{}", real["id"].as_i64().unwrap());
    let group_labels = root.join("group-labels.ndjson");
    fs::write(&group_labels, GROUP_LABELS).unwrap();
    let group_milestones = root.join("group-milestones.ndjson");
    fs::write(&group_milestones, GROUP_MILESTONES).unwrap();
    let group_issues = root.join("group-issues.ndjson");
    fs::write(&group_issues, GROUP_ISSUES).unwrap();
    let mut command = into("import-labels", "real", "8", &group_labels, false);
    checked(&mut command);
    let mut command = into("import-milestones", "real", "8", &group_milestones, false);
    checked(&mut command);
    let mut command = into("import-issues", "real", "8", &group_issues, true);
    let stdout = String::from_utf8(checked(&mut command)).unwrap();
    assert!(stdout.contains("3 issues imported"), "{stdout}");
    assert_eq!(
        api.get(&format!("{real_scope}/issues/1"))["milestone"]["iid"],
        json!(1)
    );
    let second = api.get(&format!("{real_scope}/issues/2"));
    assert_eq!(second["state"], json!("closed"));
    assert_eq!(second["closed_at"], Value::Null);
    assert_eq!(
        api.get(&format!("{real_scope}/issues/3"))["milestone"],
        Value::Null
    );
    // The EE multi-assignee row refuses the whole original file, without a partial import.
    let sample_records: Vec<Value> = SAMPLE_ISSUES
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    let mut ids = std::collections::BTreeSet::new();
    for record in &sample_records {
        ids.insert(record["author_id"].as_i64().unwrap());
        for note in record["notes"].as_array().unwrap() {
            if note["system"] != json!(true) {
                ids.insert(note["author_id"].as_i64().unwrap());
            }
        }
        for assignee in record["issue_assignees"].as_array().into_iter().flatten() {
            ids.insert(assignee["user_id"].as_i64().unwrap());
        }
    }
    let mut sample_map = std::collections::BTreeMap::new();
    for id in ids {
        let name = format!("source-{id}");
        checked(postgres.forge().args(["create-user", &name]));
        sample_map.insert(id, name);
    }
    fs::write(
        &identities,
        sample_map
            .iter()
            .map(|(id, name)| format!("{id}\t{name}\n"))
            .collect::<String>(),
    )
    .unwrap();
    let sample = api.post("/api/v4/projects", json!({"name": "sample"}));
    let sample_scope = format!("/api/v4/projects/{}", sample["id"].as_i64().unwrap());
    let sample_file = root.join("sample-issues.ndjson");
    fs::write(&sample_file, SAMPLE_ISSUES).unwrap();
    let result = into("import-issues", "sample", "5", &sample_file, true)
        .output()
        .unwrap();
    assert!(!result.status.success(), "the multi-assignee file imported");
    let stderr = String::from_utf8_lossy(&result.stderr);
    assert!(
        stderr.contains("multiple assignees are unsupported"),
        "{stderr}"
    );
    assert!(
        api.get(&format!("{sample_scope}/issues"))
            .as_array()
            .unwrap()
            .is_empty(),
        "a partial import survived the refusal"
    );
    // Keep every original row whose assignee fields are absent, null or empty.
    let selected: Vec<Value> = sample_records
        .iter()
        .filter(|issue| {
            let multiple = issue["issue_assignees"]
                .as_array()
                .is_some_and(|assignees| !assignees.is_empty());
            !multiple && issue.get("assignee_id").is_none_or(Value::is_null)
        })
        .cloned()
        .collect();
    assert_eq!(selected.len(), sample_records.len() - 1);
    write_ndjson(&sample_file, &selected);
    let mut command = into("import-issues", "sample", "5", &sample_file, true);
    let stdout = String::from_utf8(checked(&mut command)).unwrap();
    assert!(stdout.contains("9 issues imported"), "{stdout}");
    let imported = api
        .get(&format!("{sample_scope}/issues"))
        .as_array()
        .unwrap()
        .clone();
    assert_eq!(imported.len(), selected.len());
    assert!(!imported.is_empty());
    let mut compared = 0;
    for copied in &imported {
        let iid = copied["iid"].as_i64().unwrap();
        let original = selected
            .iter()
            .find(|issue| issue["iid"] == json!(iid))
            .unwrap();
        assert_eq!(
            copied["author"]["username"],
            json!(sample_map[&original["author_id"].as_i64().unwrap()])
        );
        assert_eq!(copied["state"], original["state"]);
        assert_eq!(
            copied["due_date"],
            original.get("due_date").cloned().unwrap_or(Value::Null)
        );
        let mut expected: Vec<(String, String)> = original["notes"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|note| {
                note["system"] != json!(true)
                    && note.get("type").is_none_or(|kind| {
                        matches!(kind.as_str(), None | Some("Note" | "DiscussionNote"))
                    })
            })
            .map(|note| {
                (
                    note["note"].as_str().unwrap().to_owned(),
                    sample_map[&note["author_id"].as_i64().unwrap()].clone(),
                )
            })
            .collect();
        let mut actual: Vec<(String, String)> = api
            .get(&format!("{sample_scope}/issues/{iid}/notes"))
            .as_array()
            .unwrap()
            .iter()
            .map(|note| {
                (
                    note["body"].as_str().unwrap().to_owned(),
                    note["author"]["username"].as_str().unwrap().to_owned(),
                )
            })
            .collect();
        expected.sort();
        actual.sort();
        assert_eq!(expected, actual);
        compared += actual.len();
    }
    assert!(compared > 0, "no user comments were compared");
    fs::write(&identities, "1\talice\n20\tbob\n").unwrap();
    let label_file = root.join("labels.ndjson");
    fs::write(
        &label_file,
        format!(
            "{}\n",
            json!({"id": 17, "project_id": 8, "title": "source-label", "type": "ProjectLabel", "color": "#ffccaa"})
        ),
    )
    .unwrap();
    let milestone_file = root.join("milestones.ndjson");
    fs::write(
        &milestone_file,
        format!(
            "{}\n",
            json!({"id": 55, "iid": 3, "project_id": 8, "title": "Release", "state": "active",
                   "created_at": time0, "updated_at": time0})
        ),
    )
    .unwrap();
    // Issues refuse to import before their relations exist.
    write_rows(&records);
    fails("import the project milestones first");
    let mut command = postgres.forge();
    command.args([
        "import-milestones",
        "--owner",
        "alice",
        "--name",
        "history",
        "--source-project",
        "8",
        "--source",
    ]);
    command.arg(&milestone_file);
    checked(&mut command);
    fails("import the project labels first");
    let mut command = postgres.forge();
    command.args([
        "import-labels",
        "--owner",
        "alice",
        "--name",
        "history",
        "--source-project",
        "8",
        "--source",
    ]);
    command.arg(&label_file);
    checked(&mut command);
    assert!(
        api.get(&format!("{scope}/issues"))
            .as_array()
            .unwrap()
            .is_empty()
    );
    fs::write(&identities, "1\talice\n").unwrap();
    fails("source user 20");
    fs::write(&identities, "1\talice\n20\tother\n").unwrap();
    fails("not a target project member");
    assert!(
        api.get(&format!("{scope}/issues"))
            .as_array()
            .unwrap()
            .is_empty()
    );
    fs::write(&identities, "1\talice\n20\tbob\n").unwrap();
    // The public subset imports first; the internal notes follow on a later replay.
    let previous = merge(
        &ticket,
        json!({"notes": [
            note.clone(),
            merge(&note, json!({"id": 73, "system": true})),
            merge(&note, json!({"id": 75, "noteable_id": 888})),
            merge(&note, json!({"id": 76, "project_id": 9})),
        ]}),
    );
    write_rows(&[
        previous,
        closed.clone(),
        restricted.clone(),
        foreign.clone(),
        locked.clone(),
    ]);
    let (first, second) = thread::scope(|pool| {
        let first = pool.spawn(|| import(&postgres).output().unwrap());
        let second = pool.spawn(|| import(&postgres).output().unwrap());
        (first.join().unwrap(), second.join().unwrap())
    });
    let logs = [
        String::from_utf8_lossy(&first.stdout).to_string(),
        String::from_utf8_lossy(&second.stdout).to_string(),
    ];
    assert!(
        logs.iter()
            .any(|log| log.contains("2 issues imported, 0 previously imported, 1 notes imported"))
    );
    assert!(
        logs.iter()
            .any(|log| log.contains("0 issues imported, 2 previously imported"))
    );
    assert!(
        logs.iter().any(
            |log| log.contains("1 foreign issues, 2 restricted or unsupported issues, 3 notes")
        )
    );
    write_rows(&records);
    runs("0 issues imported, 2 previously imported, 2 notes imported");
    runs("0 issues imported, 2 previously imported, 0 notes imported");
    let one = api.get(&format!("{scope}/issues/18"));
    assert_eq!(one["title"], json!("issue-18"));
    assert_eq!(one["start_date"], json!("2027-01-10"));
    assert_eq!(one["due_date"], json!("2027-01-15"));
    assert_eq!(one["milestone"]["iid"], json!(3));
    assert_eq!(one["labels"], json!(["source-label"]));
    assert_eq!(one["assignee"]["username"], json!("bob"));
    let two = api.get(&format!("{scope}/issues/21"));
    assert_eq!(two.get("start_date"), Some(&Value::Null));
    assert_eq!(two["closed_by"]["username"], json!("bob"));
    assert!(two["closed_at"].as_str().unwrap().starts_with("2020-01-02"));
    let notes = api.get(&format!("{scope}/issues/18/notes"));
    for imported in notes.as_array().unwrap() {
        assert_ne!(imported["imported"], false);
        assert_ne!(imported["imported_from"], "none");
    }
    let mut internal: Vec<&str> = notes
        .as_array()
        .unwrap()
        .iter()
        .filter(|note| note["internal"] == json!(true))
        .map(|note| note["body"].as_str().unwrap())
        .collect();
    internal.sort_unstable();
    assert_eq!(internal, ["Internal fixture", "Legacy internal fixture"]);
    let comment = notes
        .as_array()
        .unwrap()
        .iter()
        .find(|note| note["internal"] != json!(true))
        .unwrap();
    assert_eq!(comment["body"], json!("<ordinary text>"));
    assert_eq!(comment["author"]["username"], json!("bob"));
    assert!(
        comment["created_at"]
            .as_str()
            .unwrap()
            .starts_with("2020-01-02T03:04:05")
    );
    assert_eq!(
        api.post(
            &format!("{scope}/issues"),
            json!({"title": "after private gap"})
        )["iid"],
        json!(41)
    );
    assert_eq!(
        Api::new(&base, &other)
            .send("GET", &format!("{scope}/issues/18"), None)
            .0,
        404
    );
    // Local edits and deletions survive a later replay.
    api.expect(
        "PUT",
        &format!("{scope}/issues/18"),
        Some(json!({"title": "local change"})),
        200,
    );
    let note_id = comment["id"].as_i64().unwrap();
    api.expect(
        "DELETE",
        &format!("{scope}/issues/18/notes/{note_id}"),
        None,
        204,
    );
    runs("0 issues imported");
    assert_eq!(
        api.get(&format!("{scope}/issues/18"))["title"],
        json!("local change")
    );
    let notes = api.get(&format!("{scope}/issues/18/notes"));
    let mut bodies: Vec<&str> = notes
        .as_array()
        .unwrap()
        .iter()
        .map(|note| note["body"].as_str().unwrap())
        .collect();
    bodies.sort_unstable();
    assert_eq!(bodies, ["Internal fixture", "Legacy internal fixture"]);
    // A visibility change, an upstream edit and a reused IID all refuse.
    write_rows(&[merge(&ticket, json!({"start_date": "2027-01-16"}))]);
    fails("issue due date precedes start date");
    write_rows(&[merge(&closed, json!({"start_date": "2027-01-10"}))]);
    fails("changed since import");
    assert_eq!(
        api.get(&format!("{scope}/issues/21")).get("start_date"),
        Some(&Value::Null)
    );
    write_rows(&[merge(&ticket, json!({"start_date": "2027-01-11"}))]);
    fails("changed since import");
    write_rows(&[merge(&ticket, json!({"confidential": true}))]);
    fails("review its visibility");
    let edited = merge(
        &ticket,
        json!({"notes": [merge(&note, json!({"note": "edited upstream"}))]}),
    );
    write_rows(&[row(10, 75, json!({})), edited]);
    fails("changed since import");
    assert_eq!(iids(), [18, 21, 41]);
    write_rows(&[row(1, 18, json!({}))]);
    fails("already exists");
    assert_eq!(
        api.post(
            &format!("{scope}/issues"),
            json!({"title": "no counter leak"})
        )["iid"],
        json!(42)
    );
    // An interrupted note insert rolls both new issues back together.
    let crashnote = merge(&note, json!({"id": 81, "noteable_id": 80}));
    write_rows(&[
        row(79, 43, json!({})),
        row(80, 44, json!({"notes": [crashnote]})),
    ]);
    let trigger = "CREATE FUNCTION pause_issue_import() RETURNS trigger LANGUAGE plpgsql AS $$\n\
BEGIN IF NEW.body='<ordinary text>' THEN PERFORM pg_advisory_xact_lock(8216951); END IF; RETURN NEW; END; $$;\n\
CREATE TRIGGER pause_issue_import AFTER INSERT ON issue_notes\n\
FOR EACH ROW EXECUTE FUNCTION pause_issue_import();";
    let mut psql = Command::new("psql");
    psql.args(["-XAt", "-d", postgres.dsn.as_str(), "-c", trigger]);
    checked(&mut psql);
    let mut session = Command::new("psql")
        .args(["-XAtq", "-d", postgres.dsn.as_str()])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut lock_in = session.stdin.take().unwrap();
    lock_in
        .write_all(b"SELECT pg_advisory_lock(8216951);\n\\echo READY\n")
        .unwrap();
    lock_in.flush().unwrap();
    let mut lock_out = BufReader::new(session.stdout.take().unwrap());
    let mut ready = false;
    for _ in 0..150 {
        let mut line = String::new();
        if lock_out.read_line(&mut line).unwrap() == 0 {
            break;
        }
        if line.trim() == "READY" {
            ready = true;
            break;
        }
    }
    assert!(ready, "the lock session never reported READY");
    let mut child_command = import(&postgres);
    child_command.stdout(Stdio::null()).stderr(Stdio::null());
    let mut child = child_command.spawn().unwrap();
    let mut waiting = String::new();
    for _ in 0..180 {
        let mut query = Command::new("psql");
        query.args([
            "-XAt",
            "-d",
            postgres.dsn.as_str(),
            "-c",
            "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND objid=8216951 AND NOT granted",
        ]);
        waiting = String::from_utf8(checked(&mut query))
            .unwrap()
            .trim()
            .to_owned();
        if waiting == "1" {
            break;
        }
        thread::sleep(Duration::from_millis(25));
    }
    assert_eq!(
        waiting, "1",
        "the import did not reach the note transaction"
    );
    child.kill().unwrap();
    child.wait().unwrap();
    drop(lock_out);
    drop(lock_in);
    session.wait().unwrap();
    assert_eq!(iids(), [18, 21, 41, 42]);
    runs("2 issues imported");
    let notes = api.get(&format!("{scope}/issues/44/notes"));
    assert_eq!(
        notes.as_array().unwrap()[0]["body"],
        json!("<ordinary text>")
    );
    let clone = root.join("clone");
    checked(
        alice
            .git(root)
            .args(["clone", project["http_url_to_repo"].as_str().unwrap()])
            .arg(&clone),
    );
    let tip = String::from_utf8(checked(alice.git(&clone).args(["rev-parse", "HEAD"])))
        .unwrap()
        .trim()
        .to_owned();
    checked(alice.git(&clone).args(["fsck", "--full"]));
    drop(app);
    let backup_dir = root.join("backup");
    let mut backup = postgres.forge();
    backup
        .args(["backup", "--repos"])
        .arg(normal.join("repos"))
        .arg("--destination")
        .arg(&backup_dir);
    checked(&mut backup);
    let restored_db = Postgres::start(&restored);
    let mut restore = restored_db.forge();
    restore
        .args(["restore", "--source"])
        .arg(&backup_dir)
        .arg("--repos")
        .arg(restored.join("repos"));
    checked(&mut restore);
    let (_app, base2) = serve(restored_db.forge(), &restored);
    let restored_alice = GitAccount::with_token(&restored, &base2, "alice", &alice_token);
    let restored_api = Api::new(&base2, &restored_alice);
    assert_eq!(
        restored_api.get(&format!("{scope}/issues/18"))["title"],
        json!("local change")
    );
    let notes = restored_api.get(&format!("{scope}/issues/18/notes"));
    let mut bodies: Vec<&str> = notes
        .as_array()
        .unwrap()
        .iter()
        .map(|note| note["body"].as_str().unwrap())
        .collect();
    bodies.sort_unstable();
    assert_eq!(bodies, ["Internal fixture", "Legacy internal fixture"]);
    let notes = restored_api.get(&format!("{scope}/issues/44/notes"));
    assert_eq!(
        notes.as_array().unwrap()[0]["author"]["username"],
        json!("bob")
    );
    let one = restored_api.get(&format!("{scope}/issues/18"));
    assert_eq!(one["start_date"], json!("2027-01-10"));
    assert_eq!(one["milestone"]["iid"], json!(3));
    assert_eq!(one["labels"], json!(["source-label"]));
    let url = restored_api.get(&scope)["http_url_to_repo"]
        .as_str()
        .unwrap()
        .to_owned();
    let recovered = String::from_utf8(checked(restored_alice.git(&restored).args([
        "ls-remote",
        url.as_str(),
        "HEAD",
    ])))
    .unwrap()
    .split_whitespace()
    .next()
    .unwrap()
    .to_owned();
    assert_eq!(recovered, tip);
    let result = import(&restored_db).output().unwrap();
    assert!(result.status.success());
    assert!(
        String::from_utf8_lossy(&result.stdout)
            .contains("0 issues imported, 2 previously imported")
    );
}

#[test]
#[ignore = "requires local PostgreSQL executables, Git and curl"]
fn issue_import_keeps_an_individual_discussion_address_through_the_first_reply() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    let db = Postgres::start(root);
    let (_app, base) = serve(db.forge(), root);
    let owner = GitAccount::create(&db, root, &base, "owner");
    let reader = GitAccount::create(&db, root, &base, "reader");
    let outsider = GitAccount::create(&db, root, &base, "outsider");
    let api = Api::new(&base, &owner);
    let peer = Api::new(&base, &reader);
    let project = api.post(
        "/api/v4/projects",
        json!({"name":"history","visibility":"private","initialize_with_readme":true}),
    );
    let project = format!("/api/v4/projects/{}", project["id"]);
    api.post(
        &format!("{project}/members"),
        json!({"user_id":peer.get("/api/v4/user")["id"],"access_level":20}),
    );

    let users = root.join("users.tsv");
    fs::write(&users, "1\towner\n20\treader\n").unwrap();
    let source = root.join("issues.ndjson");
    let stamp = "2020-01-02T03:04:05Z";
    let note = |id: i64, kind: Option<&str>, discussion: Option<&str>| {
        json!({
            "id":id,"project_id":8,"noteable_type":"Issue","noteable_id":70,"author_id":20,
            "type":kind,"discussion_id":discussion,"note":format!("Message {id}"),
            "system":false,"created_at":stamp,"updated_at":stamp
        })
    };
    let ordinary = "a".repeat(40);
    let nested = "b".repeat(40);
    let explicit = "c".repeat(40);
    let load = |address: &str| {
        let issue = json!({
            "project_id":8,"author_id":1,"id":70,"iid":18,"title":"Read after import",
            "state":"opened","description":"text","confidential":false,"created_at":stamp,"updated_at":stamp,
            "notes":[note(71,None,Some(address)),note(72,Some("DiscussionNote"),Some(&nested)),note(73,Some("Note"),Some(&explicit)),note(74,None,None)]
        });
        fs::write(&source, format!("{issue}\n")).unwrap();
        db.forge()
            .args([
                "import-issues",
                "--owner",
                "owner",
                "--name",
                "history",
                "--source-project",
                "8",
                "--source",
            ])
            .arg(&source)
            .arg("--users")
            .arg(&users)
            .output()
            .unwrap()
            .status
            .success()
    };
    let discussions = format!("{project}/issues/18/discussions");
    let url = format!("{discussions}/{ordinary}");
    assert!(load(&ordinary));
    let before = api.get(&discussions);
    assert_eq!(before.as_array().unwrap().len(), 4);
    let one = api.get(&url);
    assert_eq!(one["id"], ordinary);
    assert_eq!(one["individual_note"], true);
    assert_eq!(one["notes"][0]["body"], "Message 71");
    assert_eq!(one["notes"][0]["author"]["username"], "reader");
    assert_eq!(
        api.get(&format!("{discussions}/{nested}"))["individual_note"],
        false
    );
    assert_eq!(
        api.get(&format!("{discussions}/{explicit}"))["individual_note"],
        true
    );
    Api::new(&base, &outsider).expect("GET", &url, None, 404);
    assert!(load(&ordinary));
    assert!(!load(&"d".repeat(40)));
    assert_eq!(api.get(&discussions), before);
    assert_eq!(peer.get(&url)["id"], ordinary);
    peer.post(&format!("{url}/notes"), json!({"body":"Reply"}));
    let after = api.get(&url);
    assert_eq!(after["id"], ordinary);
    assert_eq!(after["individual_note"], false);
    assert_eq!(after["notes"].as_array().unwrap().len(), 2);
    assert_eq!(after["notes"][0]["id"], one["notes"][0]["id"]);
    assert_eq!(after["notes"][1]["body"], "Reply");
    assert!(load(&ordinary));
    assert_eq!(api.get(&url), after);
}
