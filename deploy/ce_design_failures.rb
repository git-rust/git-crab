# frozen_string_literal: true

require 'json'

# The stock RSpec JSON hides the stack of a failure followed by a failing
# after hook. Both formatters observe the same run. Only RSpec decides status.
class GitCrabDesignFailures
  RSpec::Core::Formatters.register self, :example_failed

  def initialize(output)
    @output = output
  end

  def example_failed(notification)
    example = notification.example
    return unless example.exception.is_a?(RSpec::Core::MultipleExceptionError)

    first = example.exception.all_exceptions.first
    frames = Array(first.backtrace).filter_map do |frame|
      path, line = RSpec::Core::Metadata.relative_path(frame).split(':', 3)
      "#{path}:#{line}" if path == example.metadata[:file_path] || path == './qa/specs/spec_helper.rb'
    end
    @output.puts JSON.generate(id: example.id, class: first.class.name, backtrace: frames)
  end
end
