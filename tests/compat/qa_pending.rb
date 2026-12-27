# frozen_string_literal: true

require 'json'

# The stock JSON formatter emits "pending" for both outcomes. Keep the
# original report and record only the IDs and flags RSpec can distinguish.
class GitCrabQAPending
  RSpec::Core::Formatters.register self, :stop

  def initialize(output)
    @output = output
  end

  def stop(group)
    rows = group.notifications.filter_map do |notification|
      example = notification.example
      result = example.execution_result
      next unless result.status == :pending

      { id: example.id, skipped: result.example_skipped? }
    end
    @output.write(JSON.generate(rows))
  end
end
