# Read the model's enum from the same CE installation as the CI snapshot.
# No project data, database changes or worker calls are needed.
require 'json'

pin = '1d622aeef067af01274e9569ac3760c8c15c7e1d'
revision = File.read(Rails.root.join('REVISION')).strip
abort 'unexpected CE revision' unless [pin, pin[0, 11]].include?(revision)

codes = Ci::JobArtifact.defined_enums.fetch('locked')
held = codes.values_at('artifacts_locked', 'locked').compact.uniq
unlocked = codes.fetch('unlocked')
abort 'unsupported CE artifact locks' unless held.size == 1 &&
  held.first.is_a?(Integer) && unlocked.is_a?(Integer) && held.first != unlocked

puts JSON.generate(revision: pin, locked: held.first, unlocked: unlocked)
