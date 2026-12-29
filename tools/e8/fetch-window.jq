# The API only reports UTC days -29 through today. SQL verifies the older rows.
([$src[0].counts[] | select((.project_id|tostring)==$project and .day >= $first)
   | {date:.day,count:.fetches}] | sort_by(.date) | reverse) as $days |
length==1 and .[0].fetches=={days:$days,total:([$days[].count]|add//0)}
